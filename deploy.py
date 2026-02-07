#!/usr/bin/env python3
"""
EC2 Alarm Aggregator - Deployment Script

DISCLAIMER: This solution is provided by AWS Solutions Architect as a pre-sales
reference architecture only. If deployed to a production environment, any resulting
issues, data loss, or costs incurred are the sole responsibility of the customer.

Usage:
    python deploy.py
    python deploy.py --config my_config.json
"""

import argparse
import json
import io
import os
import sys
import time
import zipfile

import boto3
from botocore.exceptions import ClientError

LAMBDA_DIR = os.path.join(os.path.dirname(__file__), "lambda_function")


def load_config(config_path: str) -> dict:
    """Load and validate configuration file."""
    if not os.path.exists(config_path):
        print(f"ERROR: Config file not found: {config_path}")
        print("Please copy config.example.json to config.json and edit it.")
        sys.exit(1)

    with open(config_path) as f:
        config = json.load(f)

    required = ["region", "project_name", "notification_emails"]
    for key in required:
        if key not in config:
            print(f"ERROR: Missing required config key: {key}")
            sys.exit(1)

    if not config["notification_emails"]:
        print("ERROR: notification_emails must contain at least one email address.")
        sys.exit(1)

    return config


def get_account_id(sts_client) -> str:
    """Get current AWS account ID."""
    return sts_client.get_caller_identity()["Account"]


def create_dynamodb_table(dynamodb_client, table_name: str) -> str:
    """Create DynamoDB table for alarm caching."""
    print(f"  Creating DynamoDB table: {table_name}")
    try:
        dynamodb_client.create_table(
            TableName=table_name,
            KeySchema=[{"AttributeName": "alarm_id", "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": "alarm_id", "AttributeType": "S"}],
            BillingMode="PAY_PER_REQUEST",
        )
        waiter = dynamodb_client.get_waiter("table_exists")
        waiter.wait(TableName=table_name)
    except ClientError as e:
        if e.response["Error"]["Code"] == "ResourceInUseException":
            print(f"    Table {table_name} already exists, skipping.")
        else:
            raise

    # Enable TTL
    try:
        dynamodb_client.update_time_to_live(
            TableName=table_name,
            TimeToLiveSpecification={"Enabled": True, "AttributeName": "ttl"},
        )
    except ClientError:
        pass  # TTL may already be enabled

    table_arn = dynamodb_client.describe_table(TableName=table_name)["Table"]["TableArn"]
    print(f"    Table ARN: {table_arn}")
    return table_arn


def create_sns_topics(sns_client, project_name: str, emails: list) -> tuple:
    """Create SNS topics for alarm aggregation and email notification."""
    # Alarm aggregator topic (receives raw alarms)
    print(f"  Creating SNS topic: {project_name}-alarm-aggregator")
    resp = sns_client.create_topic(Name=f"{project_name}-alarm-aggregator")
    aggregator_arn = resp["TopicArn"]
    print(f"    Topic ARN: {aggregator_arn}")

    # Email notification topic (sends consolidated emails)
    print(f"  Creating SNS topic: {project_name}-email-notification")
    resp = sns_client.create_topic(Name=f"{project_name}-email-notification")
    email_topic_arn = resp["TopicArn"]
    print(f"    Topic ARN: {email_topic_arn}")

    # Subscribe email addresses
    for email in emails:
        print(f"    Subscribing: {email}")
        sns_client.subscribe(
            TopicArn=email_topic_arn,
            Protocol="email",
            Endpoint=email,
        )

    print("    ⚠️  Please check your email and CONFIRM the SNS subscription!")
    return aggregator_arn, email_topic_arn


def create_lambda_role(iam_client, project_name: str, region: str,
                       account_id: str, dynamodb_arn: str,
                       email_topic_arn: str) -> str:
    """Create IAM role for Lambda function."""
    role_name = f"{project_name}-lambda-role"
    print(f"  Creating IAM role: {role_name}")

    assume_role_policy = json.dumps({
        "Version": "2012-10-17",
        "Statement": [{
            "Effect": "Allow",
            "Principal": {"Service": "lambda.amazonaws.com"},
            "Action": "sts:AssumeRole",
        }],
    })

    try:
        resp = iam_client.create_role(
            RoleName=role_name,
            AssumeRolePolicyDocument=assume_role_policy,
            Description="IAM role for EC2 Alarm Aggregator Lambda",
        )
        role_arn = resp["Role"]["Arn"]
    except ClientError as e:
        if e.response["Error"]["Code"] == "EntityAlreadyExists":
            print(f"    Role {role_name} already exists, updating policy.")
            role_arn = iam_client.get_role(RoleName=role_name)["Role"]["Arn"]
        else:
            raise

    # Attach inline policy
    policy = json.dumps({
        "Version": "2012-10-17",
        "Statement": [
            {
                "Effect": "Allow",
                "Action": [
                    "logs:CreateLogGroup",
                    "logs:CreateLogStream",
                    "logs:PutLogEvents",
                ],
                "Resource": f"arn:aws:logs:{region}:{account_id}:*",
            },
            {
                "Effect": "Allow",
                "Action": [
                    "dynamodb:PutItem",
                    "dynamodb:GetItem",
                    "dynamodb:Scan",
                    "dynamodb:DeleteItem",
                ],
                "Resource": dynamodb_arn,
            },
            {
                "Effect": "Allow",
                "Action": ["sns:Publish"],
                "Resource": email_topic_arn,
            },
            {
                "Effect": "Allow",
                "Action": ["ec2:DescribeInstances"],
                "Resource": "*",
            },
        ],
    })

    iam_client.put_role_policy(
        RoleName=role_name,
        PolicyName=f"{project_name}-lambda-policy",
        PolicyDocument=policy,
    )

    print(f"    Role ARN: {role_arn}")
    # Wait for IAM propagation
    print("    Waiting for IAM role propagation (10s)...")
    time.sleep(10)
    return role_arn


def create_lambda_zip() -> bytes:
    """Package Lambda function code into a zip file in memory."""
    source_file = os.path.join(LAMBDA_DIR, "alarm_aggregator.py")
    if not os.path.exists(source_file):
        print(f"ERROR: Lambda source not found: {source_file}")
        sys.exit(1)

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.write(source_file, "alarm_aggregator.py")
    return buf.getvalue()


def create_lambda_function(lambda_client, project_name: str, role_arn: str,
                           config: dict, dynamodb_table: str,
                           email_topic_arn: str) -> str:
    """Create or update Lambda function."""
    function_name = f"{project_name}-aggregator"
    print(f"  Creating Lambda function: {function_name}")

    zip_bytes = create_lambda_zip()
    env_vars = {
        "DYNAMODB_TABLE": dynamodb_table,
        "SNS_TOPIC_ARN": email_topic_arn,
        "AGGREGATION_WINDOW": str(config.get("aggregation_window_minutes", 5)),
        "REGION": config["region"],
    }

    try:
        resp = lambda_client.create_function(
            FunctionName=function_name,
            Runtime="python3.12",
            Role=role_arn,
            Handler="alarm_aggregator.lambda_handler",
            Code={"ZipFile": zip_bytes},
            Timeout=300,
            MemorySize=256,
            Environment={"Variables": env_vars},
            Description="Aggregates EC2 CloudWatch alarms into a single email",
        )
        function_arn = resp["FunctionArn"]
    except ClientError as e:
        if e.response["Error"]["Code"] == "ResourceConflictException":
            print(f"    Function {function_name} already exists, updating code.")
            lambda_client.update_function_code(
                FunctionName=function_name, ZipFile=zip_bytes
            )
            lambda_client.update_function_configuration(
                FunctionName=function_name,
                Environment={"Variables": env_vars},
                Timeout=60,
                MemorySize=256,
            )
            function_arn = lambda_client.get_function(FunctionName=function_name)[
                "Configuration"
            ]["FunctionArn"]
        else:
            raise

    print(f"    Function ARN: {function_arn}")
    return function_arn


def setup_sns_to_lambda(sns_client, lambda_client, aggregator_arn: str,
                        function_name: str, function_arn: str):
    """Subscribe Lambda to the alarm aggregator SNS topic."""
    print("  Connecting SNS topic -> Lambda")

    # Add Lambda permission for SNS
    try:
        lambda_client.add_permission(
            FunctionName=function_name,
            StatementId="AllowSNSInvoke",
            Action="lambda:InvokeFunction",
            Principal="sns.amazonaws.com",
            SourceArn=aggregator_arn,
        )
    except ClientError as e:
        if e.response["Error"]["Code"] == "ResourceConflictException":
            pass  # Permission already exists
        else:
            raise

    # Subscribe Lambda to SNS
    sns_client.subscribe(
        TopicArn=aggregator_arn,
        Protocol="lambda",
        Endpoint=function_arn,
    )
    print("    SNS -> Lambda subscription created.")


def create_eventbridge_rule(events_client, lambda_client, project_name: str,
                            function_arn: str, interval_minutes: int):
    """Create EventBridge rule to trigger Lambda on schedule."""
    rule_name = f"{project_name}-aggregation-trigger"
    print(f"  Creating EventBridge rule: {rule_name} (every {interval_minutes} min)")

    resp = events_client.put_rule(
        Name=rule_name,
        ScheduleExpression=f"rate({interval_minutes} minutes)" if interval_minutes > 1
        else "rate(1 minute)",
        State="ENABLED",
        Description="Triggers alarm aggregation Lambda on schedule",
    )
    rule_arn = resp["RuleArn"]

    # Add Lambda permission for EventBridge
    try:
        lambda_client.add_permission(
            FunctionName=function_arn.split(":")[-1],
            StatementId="AllowEventBridgeInvoke",
            Action="lambda:InvokeFunction",
            Principal="events.amazonaws.com",
            SourceArn=rule_arn,
        )
    except ClientError as e:
        if e.response["Error"]["Code"] == "ResourceConflictException":
            pass
        else:
            raise

    # Add Lambda as target
    events_client.put_targets(
        Rule=rule_name,
        Targets=[{
            "Id": "alarm-aggregator-lambda",
            "Arn": function_arn,
            "Input": json.dumps({"source": "scheduled"}),
        }],
    )
    print(f"    Rule ARN: {rule_arn}")


def get_ec2_instances(ec2_client, tag_key: str, tag_value: str) -> list:
    """Get running EC2 instances matching the specified tag."""
    print(f"  Finding EC2 instances with tag {tag_key}={tag_value}")

    paginator = ec2_client.get_paginator("describe_instances")
    instances = []

    for page in paginator.paginate(
        Filters=[
            {"Name": f"tag:{tag_key}", "Values": [tag_value]},
            {"Name": "instance-state-name", "Values": ["running"]},
        ]
    ):
        for reservation in page["Reservations"]:
            for inst in reservation["Instances"]:
                name = ""
                for tag in inst.get("Tags", []):
                    if tag["Key"] == "Name":
                        name = tag["Value"]
                        break
                instances.append({
                    "id": inst["InstanceId"],
                    "name": name or inst["InstanceId"],
                })

    print(f"    Found {len(instances)} instances")
    return instances


def create_cloudwatch_alarms(cw_client, instances: list, config: dict,
                             aggregator_arn: str) -> int:
    """Create CloudWatch alarms for each EC2 instance based on config toggles."""
    project = config["project_name"]
    eval_periods = config.get("alarm_evaluation_periods", 3)
    period = config.get("alarm_period_seconds", 300)
    alarms_cfg = config.get("alarms", {})
    total_created = 0

    print(f"  Creating CloudWatch alarms for {len(instances)} instances")

    # Show which alarm types are enabled
    for atype, acfg in alarms_cfg.items():
        status = "ON" if acfg.get("enabled", False) else "OFF"
        print(f"    [{status}] {atype}: {acfg.get('description', '')}")

    for inst in instances:
        iid = inst["id"]
        name = inst["name"]
        count = 0

        # --- CPU Utilization ---
        cpu_cfg = alarms_cfg.get("cpu_high", {})
        if cpu_cfg.get("enabled", True):
            threshold = cpu_cfg.get("threshold", 80)
            cw_client.put_metric_alarm(
                AlarmName=f"{project}-cpu-high-{iid}",
                ComparisonOperator="GreaterThanThreshold",
                EvaluationPeriods=eval_periods,
                MetricName="CPUUtilization",
                Namespace="AWS/EC2",
                Period=period,
                Statistic="Average",
                Threshold=float(threshold),
                AlarmDescription=f"CPU utilization exceeds {threshold}% on {name} ({iid})",
                TreatMissingData="notBreaching",
                Dimensions=[{"Name": "InstanceId", "Value": iid}],
                AlarmActions=[aggregator_arn],
                OKActions=[aggregator_arn],
            )
            count += 1

        # --- Status Check ---
        sc_cfg = alarms_cfg.get("status_check", {})
        if sc_cfg.get("enabled", True):
            cw_client.put_metric_alarm(
                AlarmName=f"{project}-status-check-{iid}",
                ComparisonOperator="GreaterThanThreshold",
                EvaluationPeriods=2,
                MetricName="StatusCheckFailed",
                Namespace="AWS/EC2",
                Period=300,
                Statistic="Maximum",
                Threshold=0,
                AlarmDescription=f"Status check failed on {name} ({iid})",
                TreatMissingData="notBreaching",
                Dimensions=[{"Name": "InstanceId", "Value": iid}],
                AlarmActions=[aggregator_arn],
                OKActions=[aggregator_arn],
            )
            count += 1

        # --- Memory (requires CloudWatch Agent) ---
        mem_cfg = alarms_cfg.get("memory_high", {})
        if mem_cfg.get("enabled", False):
            threshold = mem_cfg.get("threshold", 85)
            cw_client.put_metric_alarm(
                AlarmName=f"{project}-mem-high-{iid}",
                ComparisonOperator="GreaterThanThreshold",
                EvaluationPeriods=eval_periods,
                MetricName="mem_used_percent",
                Namespace="CWAgent",
                Period=period,
                Statistic="Average",
                Threshold=float(threshold),
                AlarmDescription=f"Memory usage exceeds {threshold}% on {name} ({iid})",
                TreatMissingData="notBreaching",
                Dimensions=[{"Name": "InstanceId", "Value": iid}],
                AlarmActions=[aggregator_arn],
                OKActions=[aggregator_arn],
            )
            count += 1

        # --- Disk (requires CloudWatch Agent) ---
        disk_cfg = alarms_cfg.get("disk_high", {})
        if disk_cfg.get("enabled", False):
            threshold = disk_cfg.get("threshold", 85)
            disk_path = disk_cfg.get("path", "/")
            fstype = disk_cfg.get("fstype", "xfs")
            cw_client.put_metric_alarm(
                AlarmName=f"{project}-disk-high-{iid}",
                ComparisonOperator="GreaterThanThreshold",
                EvaluationPeriods=eval_periods,
                MetricName="disk_used_percent",
                Namespace="CWAgent",
                Period=period,
                Statistic="Average",
                Threshold=float(threshold),
                AlarmDescription=f"Disk usage exceeds {threshold}% on {name} ({iid})",
                TreatMissingData="notBreaching",
                Dimensions=[
                    {"Name": "InstanceId", "Value": iid},
                    {"Name": "path", "Value": disk_path},
                    {"Name": "fstype", "Value": fstype},
                ],
                AlarmActions=[aggregator_arn],
                OKActions=[aggregator_arn],
            )
            count += 1

        # --- Network In ---
        netin_cfg = alarms_cfg.get("network_in_high", {})
        if netin_cfg.get("enabled", False):
            threshold = netin_cfg.get("threshold", 500000000)
            cw_client.put_metric_alarm(
                AlarmName=f"{project}-net-in-high-{iid}",
                ComparisonOperator="GreaterThanThreshold",
                EvaluationPeriods=eval_periods,
                MetricName="NetworkIn",
                Namespace="AWS/EC2",
                Period=period,
                Statistic="Sum",  # Sum for cumulative bytes over period
                Threshold=float(threshold),
                AlarmDescription=f"Network inbound exceeds threshold on {name} ({iid})",
                TreatMissingData="notBreaching",
                Dimensions=[{"Name": "InstanceId", "Value": iid}],
                AlarmActions=[aggregator_arn],
                OKActions=[aggregator_arn],
            )
            count += 1

        # --- Network Out ---
        netout_cfg = alarms_cfg.get("network_out_high", {})
        if netout_cfg.get("enabled", False):
            threshold = netout_cfg.get("threshold", 500000000)
            cw_client.put_metric_alarm(
                AlarmName=f"{project}-net-out-high-{iid}",
                ComparisonOperator="GreaterThanThreshold",
                EvaluationPeriods=eval_periods,
                MetricName="NetworkOut",
                Namespace="AWS/EC2",
                Period=period,
                Statistic="Sum",  # Sum for cumulative bytes over period
                Threshold=float(threshold),
                AlarmDescription=f"Network outbound exceeds threshold on {name} ({iid})",
                TreatMissingData="notBreaching",
                Dimensions=[{"Name": "InstanceId", "Value": iid}],
                AlarmActions=[aggregator_arn],
                OKActions=[aggregator_arn],
            )
            count += 1

        # --- CPU Credit Balance (T-series only) ---
        credit_cfg = alarms_cfg.get("cpu_credit_low", {})
        if credit_cfg.get("enabled", False):
            threshold = credit_cfg.get("threshold", 50)
            cw_client.put_metric_alarm(
                AlarmName=f"{project}-cpu-credit-low-{iid}",
                ComparisonOperator="LessThanThreshold",
                EvaluationPeriods=eval_periods,
                MetricName="CPUCreditBalance",
                Namespace="AWS/EC2",
                Period=period,
                Statistic="Average",
                Threshold=float(threshold),
                AlarmDescription=f"CPU credit balance below {threshold} on {name} ({iid})",
                TreatMissingData="notBreaching",
                Dimensions=[{"Name": "InstanceId", "Value": iid}],
                AlarmActions=[aggregator_arn],
                OKActions=[aggregator_arn],
            )
            count += 1

        total_created += count
        print(f"    {name} ({iid}): {count} alarms")

    print(f"    Total alarms created: {total_created}")
    return total_created


def save_deployment_state(config: dict, resources: dict):
    """Save deployment state for cleanup."""
    state = {"config": config, "resources": resources}
    state_path = os.path.join(os.path.dirname(__file__), ".deployment_state.json")
    with open(state_path, "w") as f:
        json.dump(state, f, indent=2)
    print(f"\n  Deployment state saved to: {state_path}")


def main():
    parser = argparse.ArgumentParser(description="Deploy EC2 Alarm Aggregator")
    parser.add_argument(
        "--config", default="config.json",
        help="Path to config file (default: config.json)",
    )
    args = parser.parse_args()

    config_path = os.path.join(os.path.dirname(__file__), args.config)
    config = load_config(config_path)
    region = config["region"]
    project = config["project_name"]

    print("=" * 60)
    print("  EC2 Alarm Aggregator - Deployment")
    print("=" * 60)
    print(f"  Region:  {region}")
    print(f"  Project: {project}")
    print()

    # Initialize AWS clients
    session = boto3.Session(region_name=region)
    sts = session.client("sts")
    ec2 = session.client("ec2")
    sns = session.client("sns")
    iam = session.client("iam")
    lam = session.client("lambda")
    cw = session.client("cloudwatch")
    dynamodb = session.client("dynamodb")
    events = session.client("events")

    account_id = get_account_id(sts)
    print(f"  Account: {account_id}\n")

    # Track created resources for cleanup
    resources = {"region": region, "project_name": project, "account_id": account_id}

    # Step 1: DynamoDB
    print("[1/7] DynamoDB Table")
    table_name = f"{project}-alarm-cache"
    dynamodb_arn = create_dynamodb_table(dynamodb, table_name)
    resources["dynamodb_table"] = table_name
    resources["dynamodb_arn"] = dynamodb_arn

    # Step 2: SNS Topics
    print("\n[2/7] SNS Topics")
    aggregator_arn, email_topic_arn = create_sns_topics(
        sns, project, config["notification_emails"]
    )
    resources["aggregator_topic_arn"] = aggregator_arn
    resources["email_topic_arn"] = email_topic_arn

    # Step 3: IAM Role
    print("\n[3/7] IAM Role")
    role_arn = create_lambda_role(
        iam, project, region, account_id, dynamodb_arn, email_topic_arn
    )
    resources["lambda_role_name"] = f"{project}-lambda-role"

    # Step 4: Lambda Function
    print("\n[4/7] Lambda Function")
    function_arn = create_lambda_function(
        lam, project, role_arn, config, table_name, email_topic_arn
    )
    function_name = f"{project}-aggregator"
    resources["lambda_function_name"] = function_name
    resources["lambda_function_arn"] = function_arn

    # Step 5: SNS -> Lambda subscription
    print("\n[5/7] SNS -> Lambda Subscription")
    setup_sns_to_lambda(sns, lam, aggregator_arn, function_name, function_arn)

    # Step 6: EventBridge scheduled rule
    print("\n[6/7] EventBridge Scheduled Rule")
    interval = config.get("aggregation_window_minutes", 5)
    create_eventbridge_rule(events, lam, project, function_arn, interval)
    resources["eventbridge_rule_name"] = f"{project}-aggregation-trigger"

    # Step 7: CloudWatch Alarms
    print("\n[7/7] CloudWatch Alarms")
    instances = get_ec2_instances(
        ec2, config.get("ec2_filter_tag_key", "Monitor"),
        config.get("ec2_filter_tag_value", "true"),
    )
    total_alarms = 0
    if instances:
        total_alarms = create_cloudwatch_alarms(cw, instances, config, aggregator_arn)
        resources["instance_ids"] = [i["id"] for i in instances]
        # Save enabled alarm types for cleanup
        resources["alarm_types"] = [
            k for k, v in config.get("alarms", {}).items() if v.get("enabled", False)
        ]
    else:
        print("    WARNING: No matching EC2 instances found.")
        print(f"    Make sure instances are tagged with "
              f"{config.get('ec2_filter_tag_key', 'Monitor')}="
              f"{config.get('ec2_filter_tag_value', 'true')}")
        resources["instance_ids"] = []
        resources["alarm_types"] = []

    # Save state
    save_deployment_state(config, resources)

    print("\n" + "=" * 60)
    print("  Deployment Complete!")
    print("=" * 60)
    print(f"  Monitored instances: {len(instances)}")
    print(f"  Alarms created:      {total_alarms}")
    print(f"  Aggregation window:  {interval} minutes")
    print(f"\n  ⚠️  Remember to confirm the SNS email subscription!")
    print("=" * 60)


if __name__ == "__main__":
    main()
