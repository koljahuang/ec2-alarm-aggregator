"""
EC2 Alarm Aggregator - Lambda Function

Receives individual CloudWatch Alarm notifications via SNS, caches them in
DynamoDB, and periodically sends a single consolidated email with all alarm
details.

DISCLAIMER: This solution is provided by AWS Solutions Architect as a pre-sales
reference architecture only. If deployed to a production environment, any resulting
issues, data loss, or costs incurred are the sole responsibility of the customer.
"""

import json
import os
import time

import boto3
from datetime import datetime, timezone

DYNAMODB_TABLE = os.environ["DYNAMODB_TABLE"]
SNS_TOPIC_ARN = os.environ["SNS_TOPIC_ARN"]
AGGREGATION_WINDOW = int(os.environ.get("AGGREGATION_WINDOW", 5))
REGION = os.environ.get("REGION", "ap-northeast-1")

dynamodb = boto3.resource("dynamodb")
table = dynamodb.Table(DYNAMODB_TABLE)
sns = boto3.client("sns")
ec2 = boto3.client("ec2", region_name=REGION)

_instance_name_cache = {}


def get_instance_name(instance_id: str) -> str:
    """
    Retrieve the Name tag of an EC2 instance.
    
    This function caches instance names to avoid repeated API calls to EC2.
    If the instance doesn't have a Name tag, returns the instance ID.
    
    Args:
        instance_id: EC2 instance ID (e.g., "i-0abc123def")
    
    Returns:
        Instance Name tag value or instance ID if no Name tag exists
    
    Example:
        >>> get_instance_name("i-0abc123def")
        "web-server-01"
    """
    # Check cache first to avoid repeated EC2 API calls
    if instance_id in _instance_name_cache:
        return _instance_name_cache[instance_id]
    
    try:
        # Query EC2 for instance details
        resp = ec2.describe_instances(InstanceIds=[instance_id])
        for res in resp.get("Reservations", []):
            for inst in res.get("Instances", []):
                # Look for the Name tag
                for tag in inst.get("Tags", []):
                    if tag["Key"] == "Name":
                        # Cache the name for future calls
                        _instance_name_cache[instance_id] = tag["Value"]
                        return tag["Value"]
    except Exception:
        # If EC2 API call fails, fall back to instance ID
        pass
    
    # No Name tag found, cache and return instance ID
    _instance_name_cache[instance_id] = instance_id
    return instance_id


def store_alarm(alarm_data: dict):
    """
    Cache an alarm event in DynamoDB.
    
    This function is called when SNS triggers the Lambda with a CloudWatch alarm.
    It extracts key alarm information and stores it in DynamoDB with a TTL.
    
    Data Flow:
    1. CloudWatch Alarm triggers → SNS publishes to alarm-aggregator topic
    2. SNS invokes Lambda with alarm event
    3. Lambda calls store_alarm() to cache the alarm
    4. Alarm is stored in DynamoDB with TTL = now + (AGGREGATION_WINDOW * 2)
    5. DynamoDB automatically deletes expired items after TTL
    
    Args:
        alarm_data: CloudWatch alarm event data (parsed from SNS message)
    
    Example alarm_data structure:
        {
            "AlarmName": "ec2-alarm-aggregator-cpu-high-i-0abc123def",
            "NewStateValue": "ALARM",
            "OldStateValue": "OK",
            "NewStateReason": "Threshold Crossed: 1 out of 3 datapoints [92.5] was >= 80.0",
            "StateChangeTime": "2026-02-07T10:00:00.000+0000",
            "Trigger": {
                "MetricName": "CPUUtilization",
                "Threshold": 80.0,
                "Dimensions": [
                    {"name": "InstanceId", "value": "i-0abc123def"}
                ]
            }
        }
    
    DynamoDB Item created:
        {
            "alarm_id": "ec2-alarm-aggregator-cpu-high-i-0abc123def_1707300001",
            "alarm_name": "ec2-alarm-aggregator-cpu-high-i-0abc123def",
            "instance_id": "i-0abc123def",
            "new_state": "ALARM",
            "old_state": "OK",
            "reason": "Threshold Crossed: 1 out of 3 datapoints [92.5] was >= 80.0",
            "metric": "CPUUtilization",
            "threshold": "80.0",
            "timestamp": 1707300001,
            "alarm_time": "2026-02-07T10:00:00.000+0000",
            "ttl": 1707300601
        }
    """
    # Get current Unix timestamp (seconds)
    now = int(time.time())
    
    # Calculate TTL: current time + (aggregation window × 2)
    # Example: 5 min window → TTL = now + 600 seconds
    # DynamoDB will automatically delete this item after TTL expires
    ttl = now + AGGREGATION_WINDOW * 60 * 2

    # Extract alarm name from CloudWatch alarm event
    alarm_name = alarm_data.get("AlarmName", "unknown")
    
    # Extract instance ID from alarm dimensions
    # CloudWatch alarms include dimensions like:
    # "Dimensions": [{"name": "InstanceId", "value": "i-0abc123def"}]
    dimensions = alarm_data.get("Trigger", {}).get("Dimensions", [])
    instance_id = next(
        (d["value"] for d in dimensions if d.get("name") == "InstanceId"),
        "unknown",
    )

    # Write alarm to DynamoDB
    table.put_item(
        Item={
            # Unique key: alarm_name + timestamp (prevents duplicates)
            "alarm_id": f"{alarm_name}_{now}",
            "alarm_name": alarm_name,
            "instance_id": instance_id,
            # State values: "ALARM", "OK", "INSUFFICIENT_DATA"
            "new_state": alarm_data.get("NewStateValue", "unknown"),
            "old_state": alarm_data.get("OldStateValue", "unknown"),
            # Reason explains why alarm triggered (e.g., threshold crossed)
            "reason": alarm_data.get("NewStateReason", ""),
            # Metric name (e.g., "CPUUtilization", "StatusCheckFailed")
            "metric": alarm_data.get("Trigger", {}).get("MetricName", ""),
            # Threshold value as string
            "threshold": str(alarm_data.get("Trigger", {}).get("Threshold", "")),
            # Unix timestamp for filtering in collect_and_send()
            "timestamp": now,
            # ISO 8601 timestamp for display in email
            "alarm_time": alarm_data.get("StateChangeTime", ""),
            # TTL attribute: DynamoDB deletes items when current_time > ttl
            "ttl": ttl,
        }
    )


def collect_and_send():
    """
    Collect all cached alarms and send a single consolidated email.
    
    This function is called by EventBridge on a schedule (default: every 5 minutes).
    It performs the following steps:
    
    1. Scan DynamoDB for all alarm items
    2. Filter items by timestamp (only include alarms from the last N minutes)
    3. Separate alarms into ALARM and OK states
    4. Group alarms by instance ID
    5. Build a formatted email with all alarm details
    6. Publish email to SNS topic (email-notification)
    7. Delete processed items from DynamoDB
    
    Data Flow:
    1. EventBridge triggers Lambda on schedule (e.g., every 5 minutes)
    2. Lambda calls collect_and_send()
    3. Scans DynamoDB table for all items
    4. Filters by timestamp: only include items from last AGGREGATION_WINDOW minutes
    5. Groups alarms by instance ID for better readability
    6. Builds email subject and body
    7. Publishes to email-notification SNS topic
    8. Deletes all processed items from DynamoDB
    
    Example filtering logic:
        Current time: 2026-02-07 10:05:00 (Unix: 1707300300)
        Aggregation window: 5 minutes
        Window start: 1707300300 - (5 * 60) = 1707300000
        
        Include items where: timestamp >= 1707300000
        - Item 1: timestamp=1707300001 ✓ (included)
        - Item 2: timestamp=1707299999 ✗ (excluded, too old)
        - Item 3: timestamp=1707300250 ✓ (included)
    """
    # Get current Unix timestamp
    now = int(time.time())
    
    # Calculate window start: current time - aggregation window
    # Only include alarms from the last N minutes
    window_start = now - AGGREGATION_WINDOW * 60

    # Scan entire DynamoDB table for all items
    # Note: For large tables, consider using Query with GSI instead of Scan
    response = table.scan()
    
    # Filter items by timestamp: only include recent alarms
    items = [
        i for i in response.get("Items", [])
        if int(i.get("timestamp", 0)) >= window_start
    ]

    # If no alarms in the aggregation window, skip sending email
    if not items:
        print("No alarms in aggregation window, skipping.")
        return

    # Separate alarms by state for better email formatting
    alarm_items = [i for i in items if i["new_state"] == "ALARM"]
    ok_items = [i for i in items if i["new_state"] == "OK"]

    # Build email subject and body
    subject = _build_subject(alarm_items, ok_items)
    body = _build_body(alarm_items, ok_items)

    # Publish email to SNS topic
    # SNS will deliver to all subscribed email addresses
    sns.publish(
        TopicArn=SNS_TOPIC_ARN,
        Subject=subject[:100],  # SNS subject limited to 100 chars
        Message=body,
    )
    print(f"Sent aggregated email: {len(alarm_items)} ALARM, {len(ok_items)} OK")

    # Clean up: delete all processed items from DynamoDB
    # This prevents the table from growing indefinitely
    # Note: Items are also auto-deleted by DynamoDB TTL, but we delete immediately
    for item in items:
        table.delete_item(Key={"alarm_id": item["alarm_id"]})


def _build_subject(alarm_items: list, ok_items: list) -> str:
    """
    Build email subject line.
    
    Creates a concise subject that summarizes the alarm status.
    
    Args:
        alarm_items: List of items with new_state == "ALARM"
        ok_items: List of items with new_state == "OK"
    
    Returns:
        Subject string (limited to 100 chars by SNS)
    
    Example:
        >>> _build_subject([alarm1, alarm2], [ok1])
        "[EC2 Monitor] 2 alarm(s) triggered | 1 alarm(s) recovered"
    """
    parts = []
    if alarm_items:
        parts.append(f"{len(alarm_items)} alarm(s) triggered")
    if ok_items:
        parts.append(f"{len(ok_items)} alarm(s) recovered")
    return f"[EC2 Monitor] {' | '.join(parts)}"


def _group_by_instance(items: list) -> dict:
    """
    Group alarm items by instance ID.
    
    Organizes alarms by instance for better email readability.
    
    Args:
        items: List of alarm items from DynamoDB
    
    Returns:
        Dictionary mapping instance_id → list of alarm items
    
    Example:
        >>> items = [
        ...     {"instance_id": "i-001", "metric": "CPU"},
        ...     {"instance_id": "i-001", "metric": "Memory"},
        ...     {"instance_id": "i-002", "metric": "CPU"}
        ... ]
        >>> _group_by_instance(items)
        {
            "i-001": [{"instance_id": "i-001", "metric": "CPU"}, ...],
            "i-002": [{"instance_id": "i-002", "metric": "CPU"}]
        }
    """
    grouped = {}
    for item in items:
        iid = item.get("instance_id", "unknown")
        grouped.setdefault(iid, []).append(item)
    return grouped


def _build_body(alarm_items: list, ok_items: list) -> str:
    """
    Build the consolidated email body with clear per-instance details.
    
    Creates a formatted text email that groups alarms by instance and state.
    Includes metric details, thresholds, timestamps, and summary statistics.
    
    Args:
        alarm_items: List of items with new_state == "ALARM"
        ok_items: List of items with new_state == "OK"
    
    Returns:
        Formatted email body as plain text
    
    Email Structure:
        1. Header with generation time and aggregation window
        2. ALARMS TRIGGERED section (grouped by instance)
        3. ALARMS RECOVERED section (grouped by instance)
        4. Summary statistics
        5. Footer with link to CloudWatch Console
    
    Example output:
        ============================================================
          EC2 Alarm Aggregation Report
          Generated: 2026-02-07 10:05:00 UTC
          Aggregation Window: 5 minutes
        ============================================================
        
        ALARMS TRIGGERED (2)
        ----------------------------------------
        
          Instance: web-server-01 (i-0abc123def)
            - Metric: CPUUtilization
              Threshold: 80.0
              Time: 2026-02-07T10:00:00.000+0000
              Reason: Threshold Crossed: 1 out of 3 datapoints [92.5] was >= 80.0
        
        ALARMS RECOVERED (1)
        ----------------------------------------
        
          Instance: api-server-01 (i-0ghi789jkl)
            - Metric: CPUUtilization (recovered)
              Time: 2026-02-07T09:59:00.000+0000
        
        ============================================================
          Summary
        ============================================================
          Instances affected: 3
          Alarms triggered:   2
          Alarms recovered:   1
        
          For details, visit the AWS CloudWatch Console.
        ============================================================
    """
    # Get current time in UTC for email header
    now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    
    # Build email header
    lines = [
        "=" * 60,
        "  EC2 Alarm Aggregation Report",
        f"  Generated: {now_str}",
        f"  Aggregation Window: {AGGREGATION_WINDOW} minutes",
        "=" * 60,
        "",
    ]

    # ALARM section: triggered alarms grouped by instance
    if alarm_items:
        lines.append(f"ALARMS TRIGGERED ({len(alarm_items)})")
        lines.append("-" * 40)

        # Group alarms by instance ID and sort for consistent output
        for instance_id, alarms in sorted(_group_by_instance(alarm_items).items()):
            # Get instance name from EC2 tags (cached)
            name = get_instance_name(instance_id)
            lines.append(f"\n  Instance: {name} ({instance_id})")
            
            # List all alarms for this instance
            for a in alarms:
                lines.append(f"    - Metric: {a.get('metric', 'N/A')}")
                lines.append(f"      Threshold: {a.get('threshold', 'N/A')}")
                lines.append(f"      Time: {a.get('alarm_time', 'N/A')}")
                
                # Include reason if available (truncate to 200 chars)
                reason = a.get("reason", "")
                if reason:
                    lines.append(f"      Reason: {reason[:200]}")
                lines.append("")
        lines.append("")

    # OK / recovered section: alarms that have returned to OK state
    if ok_items:
        lines.append(f"ALARMS RECOVERED ({len(ok_items)})")
        lines.append("-" * 40)

        # Group recovered alarms by instance ID
        for instance_id, alarms in sorted(_group_by_instance(ok_items).items()):
            name = get_instance_name(instance_id)
            lines.append(f"\n  Instance: {name} ({instance_id})")
            
            # List all recovered alarms for this instance
            for a in alarms:
                lines.append(f"    - Metric: {a.get('metric', 'N/A')} (recovered)")
                lines.append(f"      Time: {a.get('alarm_time', 'N/A')}")
            lines.append("")

    # Summary section: statistics
    all_ids = {i.get("instance_id", "unknown") for i in alarm_items + ok_items}
    lines.extend([
        "",
        "=" * 60,
        "  Summary",
        "=" * 60,
        f"  Instances affected: {len(all_ids)}",
        f"  Alarms triggered:   {len(alarm_items)}",
        f"  Alarms recovered:   {len(ok_items)}",
        "",
        "  For details, visit the AWS CloudWatch Console.",
        "=" * 60,
    ])

    return "\n".join(lines)


def lambda_handler(event, context):
    """
    Entry point for Lambda function. Handles two trigger types.
    
    This function is invoked by two different AWS services:
    
    1. SNS Trigger (Real-time alarm caching):
       - CloudWatch Alarm → SNS Topic (alarm-aggregator) → Lambda
       - Event contains SNS records with CloudWatch alarm data
       - Lambda calls store_alarm() to cache each alarm in DynamoDB
       - Response: 200 OK (alarm cached)
    
    2. EventBridge Trigger (Scheduled aggregation):
       - EventBridge Rule (every N minutes) → Lambda
       - Event contains {"source": "scheduled"} or {"source": "aws.events"}
       - Lambda calls collect_and_send() to aggregate and email
       - Response: 200 OK (aggregation complete)
    
    Data Flow:
    
    SNS Trigger Flow:
        CloudWatch Alarm
            ↓
        SNS Topic (alarm-aggregator)
            ↓
        Lambda (lambda_handler)
            ↓
        store_alarm() - Parse SNS message and extract alarm data
            ↓
        DynamoDB - Write alarm with TTL
            ↓
        Return 200 OK
    
    EventBridge Trigger Flow:
        EventBridge Rule (scheduled)
            ↓
        Lambda (lambda_handler)
            ↓
        collect_and_send() - Scan DynamoDB, aggregate, send email
            ↓
        SNS Topic (email-notification)
            ↓
        Email Recipients
            ↓
        Return 200 OK
    
    Args:
        event: Lambda event object
            - For SNS: {"Records": [{"EventSource": "aws:sns", "Sns": {...}}]}
            - For EventBridge: {"source": "scheduled"} or {"source": "aws.events"}
        context: Lambda context object (unused)
    
    Returns:
        Dictionary with statusCode and body message
    """
    # Check if this is a scheduled trigger from EventBridge
    if event.get("source") in ("scheduled", "aws.events"):
        print("Scheduled trigger: collecting and sending aggregated alarms")
        collect_and_send()
        return {"statusCode": 200, "body": "Aggregation complete"}

    # Otherwise, process SNS records (real-time alarm caching)
    for record in event.get("Records", []):
        if record.get("EventSource") == "aws:sns":
            # Extract the CloudWatch alarm message from SNS record
            message = record["Sns"].get("Message", "{}")
            try:
                # Parse JSON message to get CloudWatch alarm data
                alarm_data = json.loads(message)
                # Cache the alarm in DynamoDB
                store_alarm(alarm_data)
                print(f"Stored alarm: {alarm_data.get('AlarmName', 'unknown')}")
            except json.JSONDecodeError:
                # Log parsing errors but don't fail
                print(f"Failed to parse SNS message: {message[:200]}")

    return {"statusCode": 200, "body": "Alarm cached"}
