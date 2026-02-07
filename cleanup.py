#!/usr/bin/env python3
"""
EC2 Alarm Aggregator - Cleanup Script

Removes all AWS resources created by deploy.py.

DISCLAIMER: This solution is provided by AWS Solutions Architect as a pre-sales
reference architecture only. If deployed to a production environment, any resulting
issues, data loss, or costs incurred are the sole responsibility of the customer.

Usage:
    python cleanup.py
    python cleanup.py --profile my-profile
"""

import argparse
import json
import os
import sys

import boto3
from botocore.exceptions import ClientError


def load_state() -> dict:
    """Load deployment state."""
    state_path = os.path.join(os.path.dirname(__file__), ".deployment_state.json")
    if not os.path.exists(state_path):
        print("ERROR: No deployment state found (.deployment_state.json)")
        print("Cannot determine which resources to clean up.")
        sys.exit(1)

    with open(state_path) as f:
        return json.load(f)


def safe_delete(description: str, func, **kwargs):
    """Execute a delete operation with error handling."""
    try:
        func(**kwargs)
        print(f"    Deleted: {description}")
    except ClientError as e:
        code = e.response["Error"]["Code"]
        if code in ("ResourceNotFoundException", "NoSuchEntity",
                     "NotFoundException", "ResourceNotFoundFault"):
            print(f"    Already gone: {description}")
        else:
            print(f"    FAILED to delete {description}: {e}")


def main():
    parser = argparse.ArgumentParser(description="Cleanup EC2 Alarm Aggregator")
    parser.add_argument(
        "--profile",
        help="AWS profile name to use (default: use default profile or environment credentials)",
    )
    args = parser.parse_args()

    state = load_state()
    resources = state.get("resources", {})
    config = state.get("config", {})
    region = resources.get("region", config.get("region", "ap-northeast-1"))
    project = resources.get("project_name", config.get("project_name", "ec2-alarm-aggregator"))

    print("=" * 60)
    print("  EC2 Alarm Aggregator - Cleanup")
    print("=" * 60)
    print(f"  Region:  {region}")
    print(f"  Project: {project}")
    if args.profile:
        print(f"  Profile: {args.profile}")
    print()

    session = boto3.Session(region_name=region, profile_name=args.profile)
    cw = session.client("cloudwatch")
    events = session.client("events")
    lam = session.client("lambda")
    sns = session.client("sns")
    iam = session.client("iam")
    dynamodb = session.client("dynamodb")

    # Step 1: Delete CloudWatch Alarms (all types)
    print("[1/6] Removing CloudWatch Alarms")
    instance_ids = resources.get("instance_ids", [])
    # Map alarm type keys to alarm name prefixes
    alarm_prefix_map = {
        "cpu_high": "cpu-high",
        "status_check": "status-check",
        "memory_high": "mem-high",
        "disk_high": "disk-high",
        "network_in_high": "net-in-high",
        "network_out_high": "net-out-high",
        "cpu_credit_low": "cpu-credit-low",
    }
    enabled_types = resources.get("alarm_types", ["cpu_high", "status_check"])
    for iid in instance_ids:
        for atype in enabled_types:
            prefix = alarm_prefix_map.get(atype, atype)
            safe_delete(
                f"{prefix} alarm for {iid}",
                cw.delete_alarms,
                AlarmNames=[f"{project}-{prefix}-{iid}"],
            )

    # Step 2: Remove EventBridge rule
    print("\n[2/6] Removing EventBridge Rule")
    rule_name = resources.get("eventbridge_rule_name", f"{project}-aggregation-trigger")
    try:
        events.remove_targets(Rule=rule_name, Ids=["alarm-aggregator-lambda"])
        print(f"    Removed targets from rule: {rule_name}")
    except ClientError:
        pass
    safe_delete(f"Rule: {rule_name}", events.delete_rule, Name=rule_name)

    # Step 3: Delete Lambda function
    print("\n[3/6] Removing Lambda Function")
    func_name = resources.get("lambda_function_name", f"{project}-aggregator")
    safe_delete(f"Function: {func_name}", lam.delete_function, FunctionName=func_name)

    # Step 4: Delete SNS topics and subscriptions
    print("\n[4/6] Removing SNS Topics")
    for topic_key in ["aggregator_topic_arn", "email_topic_arn"]:
        topic_arn = resources.get(topic_key)
        if topic_arn:
            # Remove subscriptions first
            try:
                subs = sns.list_subscriptions_by_topic(TopicArn=topic_arn)
                for sub in subs.get("Subscriptions", []):
                    if sub["SubscriptionArn"] != "PendingConfirmation":
                        safe_delete(
                            f"Subscription: {sub['SubscriptionArn'][:60]}...",
                            sns.unsubscribe,
                            SubscriptionArn=sub["SubscriptionArn"],
                        )
            except ClientError:
                pass
            safe_delete(f"Topic: {topic_arn}", sns.delete_topic, TopicArn=topic_arn)

    # Step 5: Delete IAM role and policy
    print("\n[5/6] Removing IAM Role")
    role_name = resources.get("lambda_role_name", f"{project}-lambda-role")
    try:
        # Delete inline policies first
        policies = iam.list_role_policies(RoleName=role_name)
        for policy_name in policies.get("PolicyNames", []):
            safe_delete(
                f"Policy: {policy_name}",
                iam.delete_role_policy,
                RoleName=role_name,
                PolicyName=policy_name,
            )
    except ClientError:
        pass
    safe_delete(f"Role: {role_name}", iam.delete_role, RoleName=role_name)

    # Step 6: Delete DynamoDB table
    print("\n[6/6] Removing DynamoDB Table")
    table_name = resources.get("dynamodb_table", f"{project}-alarm-cache")
    safe_delete(f"Table: {table_name}", dynamodb.delete_table, TableName=table_name)

    # Remove state file
    state_path = os.path.join(os.path.dirname(__file__), ".deployment_state.json")
    if os.path.exists(state_path):
        os.remove(state_path)
        print(f"\n  Removed deployment state file.")

    print("\n" + "=" * 60)
    print("  Cleanup Complete!")
    print("=" * 60)


if __name__ == "__main__":
    main()
