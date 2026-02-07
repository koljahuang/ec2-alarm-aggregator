# EC2 Alarm Aggregator

> **⚠️ DISCLAIMER**: This solution is provided by AWS Solutions Architect as a **pre-sales reference architecture only**. It is intended for demonstration and proof-of-concept purposes. **If deployed to a production environment, any resulting issues, data loss, or costs incurred are the sole responsibility of the customer.** Please conduct thorough testing and review before any production deployment.

## Problem Statement

When monitoring 100+ EC2 instances with CloudWatch Alarms, each alarm triggers an individual email notification via SNS. This results in an overwhelming flood of emails that makes it difficult to assess the overall health of your infrastructure.

**Example**: 100 instances × 2 alarm types = 200 alarms. If 10% trigger simultaneously, you receive 20 separate emails in seconds.

## Solution

This solution aggregates all EC2 CloudWatch Alarms into a **single consolidated email** sent at regular intervals (default: every 5 minutes). The email clearly lists:

- Which instances are in ALARM state with metric details
- Which instances have recovered (OK state)
- Thresholds, timestamps, and state change reasons
- Summary statistics

**Result**: Instead of 20 emails, you receive 1 summary email every 5 minutes.

## Architecture

> 📊 **Full architecture diagram**: Open [`architecture-diagram.html`](architecture-diagram.html) in a browser for the interactive visual diagram with color-coded alarm types and data flow steps.

```mermaid
flowchart TD
    EC2["🖥 EC2 Instances (100+)<br/>Tagged: Monitor=true"]
    CW["⏰ CloudWatch Alarms<br/>7 types per instance"]
    SNS1["📨 SNS Topic<br/>alarm-aggregator"]
    LAMBDA["⚡ Lambda Function<br/>alarm-aggregator"]
    DB["🗄 DynamoDB Table<br/>alarm-cache (TTL enabled)"]
    EB["🕐 EventBridge Rule<br/>rate(5 minutes)"]
    SNS2["📬 SNS Topic<br/>email-notification"]
    EMAIL["📧 Email Recipients<br/>1 consolidated email / 5 min"]

    EC2 -->|"metrics"| CW
    CW -->|"alarm triggers"| SNS1
    SNS1 -->|"① invoke Lambda"| LAMBDA
    EB -->|"② scheduled trigger"| LAMBDA
    LAMBDA -->|"store_alarm()<br/>PutItem"| DB
    DB -.->|"collect_and_send()<br/>Scan"| LAMBDA
    LAMBDA -->|"Publish<br/>consolidated email"| SNS2
    SNS2 --> EMAIL
```

### Alarm Types & Default Status

All 7 alarm types are **fully implemented** in code. Toggle each via `config.json`:

| Alarm Type | Metric | Namespace | Default | Notes |
|---|---|---|---|---|
| `cpu_high` | CPUUtilization | AWS/EC2 | ✅ ON | Threshold: 80% |
| `status_check` | StatusCheckFailed | AWS/EC2 | ✅ ON | Any failure triggers |
| `memory_high` | mem_used_percent | CWAgent | ☁️ opt-in | Requires CloudWatch Agent |
| `disk_high` | disk_used_percent | CWAgent | ☁️ opt-in | Requires CloudWatch Agent |
| `network_in_high` | NetworkIn | AWS/EC2 | ⊘ OFF | 500MB default threshold |
| `network_out_high` | NetworkOut | AWS/EC2 | ⊘ OFF | 500MB default threshold |
| `cpu_credit_low` | CPUCreditBalance | AWS/EC2 | ⊘ OFF | T-series instances only |

> **Note**: `cpu_high` and `status_check` default to enabled even if the `enabled` key is missing from config. All other alarm types default to disabled and must be explicitly enabled.

## Data Flow Walkthrough

### Step 1: CloudWatch Alarm Triggers

When a metric threshold is breached, CloudWatch publishes an alarm event to the SNS topic `alarm-aggregator`:

```json
{
  "AlarmName": "ec2-alarm-aggregator-cpu-high-i-0abc123def",
  "AlarmDescription": "CPU utilization exceeds 80% on web-server-01 (i-0abc123def)",
  "AWSAccountId": "123456789012",
  "NewStateValue": "ALARM",
  "NewStateReason": "Threshold Crossed: 1 out of 3 datapoints [92.5] was >= 80.0",
  "StateChangeTime": "2026-02-07T10:00:00.000+0000",
  "Region": "ap-northeast-1",
  "OldStateValue": "OK",
  "Trigger": {
    "MetricName": "CPUUtilization",
    "Namespace": "AWS/EC2",
    "StatisticType": "Statistic",
    "Statistic": "AVERAGE",
    "Unit": "Percent",
    "Dimensions": [
      {
        "name": "InstanceId",
        "value": "i-0abc123def"
      }
    ],
    "Period": 300,
    "EvaluationPeriods": 3,
    "ComparisonOperator": "GreaterThanThreshold",
    "Threshold": 80.0
  }
}
```

### Step 2: SNS Invokes Lambda (store_alarm)

SNS immediately invokes the Lambda function with the alarm event wrapped in an SNS record:

```json
{
  "Records": [
    {
      "EventSource": "aws:sns",
      "EventVersion": "1.0",
      "Sns": {
        "Type": "Notification",
        "MessageId": "12345678-1234-1234-1234-123456789012",
        "TopicArn": "arn:aws:sns:ap-northeast-1:123456789012:ec2-alarm-aggregator-alarm-aggregator",
        "Subject": "[ALARM] ec2-alarm-aggregator-cpu-high-i-0abc123def",
        "Message": "{...CloudWatch alarm JSON...}",
        "Timestamp": "2026-02-07T10:00:01.000Z"
      }
    }
  ]
}
```

### Step 3: Lambda Parses and Stores in DynamoDB

The Lambda function's `store_alarm()` function:

1. Extracts the CloudWatch alarm JSON from the SNS message
2. Parses key fields: alarm name, instance ID, metric, threshold, state
3. Writes to DynamoDB with a TTL (Time-To-Live) set to 2× the aggregation window

**DynamoDB Item Example**:

```json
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
```

**Key Points**:
- `alarm_id` is unique per alarm event (alarm_name + timestamp)
- `timestamp` is Unix epoch (seconds) for easy filtering
- `ttl` is set to `timestamp + (AGGREGATION_WINDOW * 60 * 2)` seconds
  - Default: 5 minutes × 2 = 10 minutes
  - DynamoDB automatically deletes items after TTL expires
- Multiple alarms from the same instance are stored as separate items

### Step 4: EventBridge Triggers Lambda on Schedule

Every N minutes (default: 5), EventBridge invokes the Lambda function with a scheduled event:

```json
{
  "source": "aws.events",
  "detail-type": "Scheduled Event",
  "time": "2026-02-07T10:05:00Z"
}
```

### Step 5: Lambda Collects and Aggregates (collect_and_send)

The Lambda function's `collect_and_send()` function:

1. **Scans DynamoDB** for all items
2. **Filters by timestamp**: Only includes items from the last N minutes
   - `window_start = now - (AGGREGATION_WINDOW * 60)`
   - Example: If now is 10:05:00 and window is 5 minutes, include items from 10:00:00 onwards
3. **Groups by instance ID**: Organizes alarms per instance
4. **Separates states**: Splits into ALARM and OK items
5. **Builds email**:
   - Subject: `[EC2 Monitor] 3 alarm(s) triggered | 1 alarm(s) recovered`
   - Body: Formatted text with per-instance details
6. **Publishes to SNS**: Sends email via `email-notification` topic
7. **Cleans up**: Deletes all processed items from DynamoDB

**Filtering Logic Example**:

```
Current time: 2026-02-07 10:05:00 (Unix: 1707300300)
Aggregation window: 5 minutes
Window start: 1707300300 - (5 * 60) = 1707300000

Include items where: timestamp >= 1707300000
- Item 1: timestamp=1707300001 ✓ (included)
- Item 2: timestamp=1707299999 ✗ (excluded, too old)
- Item 3: timestamp=1707300250 ✓ (included)
```

### Step 6: Email Sent to Recipients

The consolidated email is published to the `email-notification` SNS topic, which delivers it to all subscribed email addresses:

```
============================================================
  EC2 Alarm Aggregation Report
  Generated: 2026-02-07 10:05:00 UTC
  Aggregation Window: 5 minutes
============================================================

🔴 ALARMS TRIGGERED (3)
----------------------------------------

  Instance: web-server-01 (i-0abc123def)
    - Metric: CPUUtilization
      Threshold: 80.0
      Time: 2026-02-07T10:00:00.000+0000
      Reason: Threshold Crossed: 1 out of 3 datapoints [92.5] was >= 80.0

  Instance: web-server-02 (i-0def456ghi)
    - Metric: StatusCheckFailed
      Threshold: 0.0
      Time: 2026-02-07T09:57:00.000+0000

🟢 ALARMS RECOVERED (1)
----------------------------------------

  Instance: api-server-01 (i-0ghi789jkl)
    - Metric: CPUUtilization (recovered)
      Time: 2026-02-07T09:59:00.000+0000

============================================================
  Summary
============================================================
  Instances affected: 3
  Alarms triggered:   3
  Alarms recovered:   1

  For details, visit the AWS CloudWatch Console.
============================================================
```

### Step 7: DynamoDB TTL Auto-Cleanup

Items in DynamoDB are automatically deleted after their TTL expires. This prevents the table from growing indefinitely:

- Items are marked for deletion when `current_time > ttl`
- Deletion is eventually consistent (may take up to 48 hours)
- No manual cleanup required
- Reduces storage costs

## Email Output Example

```
============================================================
  EC2 Alarm Aggregation Report
  Generated: 2026-02-07 10:00:00 UTC
  Aggregation Window: 5 minutes
============================================================

🔴 ALARMS TRIGGERED (3)
----------------------------------------

  Instance: web-server-01 (i-0abc123def)
    - Metric: CPUUtilization
      Threshold: 80.0
      Time: 2026-02-07T09:58:00.000+0000
      Reason: Threshold Crossed: 1 out of 3 datapoints [92.5] was >= 80.0

  Instance: web-server-02 (i-0def456ghi)
    - Metric: StatusCheckFailed
      Threshold: 0.0
      Time: 2026-02-07T09:57:00.000+0000

🟢 ALARMS RECOVERED (1)
----------------------------------------

  Instance: api-server-01 (i-0ghi789jkl)
    - Metric: CPUUtilization (recovered)
      Time: 2026-02-07T09:59:00.000+0000

============================================================
  Summary
============================================================
  Instances affected: 3
  Alarms triggered:   3
  Alarms recovered:   1

  For details, visit the AWS CloudWatch Console.
============================================================
```

## Prerequisites

- Python 3.9+
- AWS CLI configured with appropriate credentials
- IAM permissions for: EC2, CloudWatch, SNS, Lambda, DynamoDB, EventBridge, IAM
- (Optional) CloudWatch Agent installed on EC2 instances for memory/disk metrics

## Installation

### 1. Install Python dependencies

```bash
pip install boto3
```

Or if using a virtual environment:

```bash
python3 -m venv venv
source venv/bin/activate   # macOS/Linux
# or: venv\Scripts\activate  # Windows
pip install boto3
```

> **Note**: If running on an EC2 instance with an IAM Role or using AWS CloudShell, `boto3` is pre-installed.

### 2. Configure AWS credentials

**Option 1: Using AWS Profile (Recommended)**

```bash
# Configure a named profile
aws configure --profile my-profile

# Use the profile with deployment
python deploy.py --profile my-profile
```

**Option 2: Using Default Profile**

```bash
aws configure
```

**Option 3: Using Environment Variables**

```bash
export AWS_ACCESS_KEY_ID=your_access_key
export AWS_SECRET_ACCESS_KEY=your_secret_key
export AWS_DEFAULT_REGION=ap-northeast-1
```

**Option 4: Using IAM Role (EC2/CloudShell)**

If running on an EC2 instance with an IAM Role or using AWS CloudShell, credentials are automatically available.

### 3. Configure the solution

Copy and edit the config file:

```bash
cp config.example.json config.json
```

Edit `config.json` with your settings:

```json
{
  "region": "ap-northeast-1",
  "project_name": "ec2-alarm-aggregator",
  "ec2_filter_tag_key": "Monitor",
  "ec2_filter_tag_value": "true",
  "notification_emails": ["ops-team@example.com", "manager@example.com"],
  "alarm_evaluation_periods": 3,
  "alarm_period_seconds": 300,
  "aggregation_window_minutes": 5,
  "alarms": {
    "cpu_high": { "enabled": true, "threshold": 80 },
    "status_check": { "enabled": true },
    "memory_high": { "enabled": false, "threshold": 85 },
    "disk_high": { "enabled": false, "threshold": 85 },
    "network_in_high": { "enabled": false, "threshold": 500000000 },
    "network_out_high": { "enabled": false, "threshold": 500000000 },
    "cpu_credit_low": { "enabled": false, "threshold": 50 }
  }
}
```

### 4. Deploy

**Using default credentials:**
```bash
python deploy.py
```

**Using a specific AWS profile:**
```bash
python deploy.py --profile my-profile
```

**Using a custom config file:**
```bash
python deploy.py --config my-config.json --profile production
```

This will create all required AWS resources:
- 2 SNS Topics (alarm collector + email sender)
- 1 DynamoDB Table (alarm cache with TTL)
- 1 Lambda Function (aggregation logic)
- 1 EventBridge Rule (scheduled trigger)
- CloudWatch Alarms for all matching EC2 instances
- IAM Role and Policy for Lambda

**Output**:
```
============================================================
  EC2 Alarm Aggregator - Deployment
============================================================
  Region:  ap-northeast-1
  Project: ec2-alarm-aggregator
  Account: 123456789012

[1/7] DynamoDB Table
  Creating DynamoDB table: ec2-alarm-aggregator-alarm-cache
    Table ARN: arn:aws:dynamodb:ap-northeast-1:123456789012:table/ec2-alarm-aggregator-alarm-cache

[2/7] SNS Topics
  Creating SNS topic: ec2-alarm-aggregator-alarm-aggregator
    Topic ARN: arn:aws:sns:ap-northeast-1:123456789012:ec2-alarm-aggregator-alarm-aggregator
  Creating SNS topic: ec2-alarm-aggregator-email-notification
    Topic ARN: arn:aws:sns:ap-northeast-1:123456789012:ec2-alarm-aggregator-email-notification
    Subscribing: ops-team@example.com
    Subscribing: manager@example.com
    ⚠️  Please check your email and CONFIRM the SNS subscription!

[3/7] IAM Role
  Creating IAM role: ec2-alarm-aggregator-lambda-role
    Role ARN: arn:aws:iam::123456789012:role/ec2-alarm-aggregator-lambda-role
    Waiting for IAM role propagation (10s)...

[4/7] Lambda Function
  Creating Lambda function: ec2-alarm-aggregator-aggregator
    Function ARN: arn:aws:lambda:ap-northeast-1:123456789012:function:ec2-alarm-aggregator-aggregator

[5/7] SNS -> Lambda Subscription
  Connecting SNS topic -> Lambda
    SNS -> Lambda subscription created.

[6/7] EventBridge Scheduled Rule
  Creating EventBridge rule: ec2-alarm-aggregator-aggregation-trigger (every 5 min)
    Rule ARN: arn:aws:events:ap-northeast-1:123456789012:rule/ec2-alarm-aggregator-aggregation-trigger

[7/7] CloudWatch Alarms
  Finding EC2 instances with tag Monitor=true
    Found 3 instances
  Creating CloudWatch alarms for 3 instances
    [ON] cpu_high: CPU utilization percentage
    [ON] status_check: Instance and system status check
    [OFF] memory_high: Memory usage percentage (requires CloudWatch Agent)
    [OFF] disk_high: Disk usage percentage (requires CloudWatch Agent)
    [OFF] network_in_high: Network inbound bytes (500MB default, adjust per instance type)
    [OFF] network_out_high: Network outbound bytes (500MB default, adjust per instance type)
    [OFF] cpu_credit_low: CPU credit balance for T-series instances only
    web-server-01 (i-0abc123def): 2 alarms
    web-server-02 (i-0def456ghi): 2 alarms
    api-server-01 (i-0ghi789jkl): 2 alarms
    Total alarms created: 6

============================================================
  Deployment Complete!
============================================================
  Monitored instances: 3
  Alarms created:      6
  Aggregation window:  5 minutes

  ⚠️  Remember to confirm the SNS email subscription!
============================================================
```

### 5. Confirm email subscription

After deployment, check your email inbox and **confirm the SNS subscription** for both topics. You will receive confirmation emails from AWS SNS.

### 6. Cleanup

To remove all created resources:

**Using default credentials:**
```bash
python cleanup.py
```

**Using a specific AWS profile:**
```bash
python cleanup.py --profile my-profile
```

This will delete:
- All CloudWatch Alarms created for monitored instances
- SNS Topics and subscriptions
- Lambda Function and IAM Role
- DynamoDB Table
- EventBridge Rule

## File Structure

```
ec2-alarm-aggregator/
├── README.md                  # This file
├── architecture-diagram.html  # Architecture diagram (open in browser)
├── config.example.json        # Configuration template
├── deploy.py                  # Deploys all AWS resources
├── cleanup.py                 # Removes all AWS resources
├── .deployment_state.json     # Created by deploy.py (tracks resources)
└── lambda_function/
    └── alarm_aggregator.py    # Lambda function code
```

## Configuration Reference

### Top-Level Settings

| Parameter | Type | Description | Default |
|-----------|------|-------------|---------|
| `region` | string | AWS Region | `ap-northeast-1` |
| `project_name` | string | Resource name prefix (used for all created resources) | `ec2-alarm-aggregator` |
| `ec2_filter_tag_key` | string | Tag key to filter EC2 instances | `Monitor` |
| `ec2_filter_tag_value` | string | Tag value to filter EC2 instances | `true` |
| `notification_emails` | array | Email addresses for consolidated alarm notifications | `[]` |
| `alarm_evaluation_periods` | number | Number of periods to evaluate before triggering alarm | `3` |
| `alarm_period_seconds` | number | Evaluation period length in seconds | `300` |
| `aggregation_window_minutes` | number | Time window to aggregate alarms (minutes) | `5` |

### Alarm Types Configuration

All alarm types are configured under the `alarms` object. Each alarm type has:

- `enabled` (boolean): Enable/disable this alarm type
- `threshold` (number): Metric threshold (varies by alarm type)
- `description` (string): Human-readable description

#### 1. CPU Utilization (`cpu_high`)

Triggers when CPU usage exceeds threshold.

```json
{
  "cpu_high": {
    "enabled": true,
    "threshold": 80,
    "description": "CPU utilization percentage"
  }
}
```

- **Metric**: `CPUUtilization` (AWS/EC2 namespace)
- **Threshold**: Percentage (0-100)
- **Default**: 80%
- **Requires**: None (built-in CloudWatch metric)

#### 2. Status Check (`status_check`)

Triggers when instance or system status check fails.

```json
{
  "status_check": {
    "enabled": true,
    "description": "Instance and system status check"
  }
}
```

- **Metric**: `StatusCheckFailed` (AWS/EC2 namespace)
- **Threshold**: 0 (any failure triggers alarm)
- **Default**: Enabled
- **Requires**: None (built-in CloudWatch metric)

#### 3. Memory Usage (`memory_high`)

Triggers when memory usage exceeds threshold. **Requires CloudWatch Agent**.

```json
{
  "memory_high": {
    "enabled": false,
    "threshold": 85,
    "description": "Memory usage percentage (requires CloudWatch Agent)"
  }
}
```

- **Metric**: `mem_used_percent` (CWAgent namespace)
- **Threshold**: Percentage (0-100)
- **Default**: 85%
- **Requires**: CloudWatch Agent installed and configured on EC2 instances

**Setup CloudWatch Agent**:

1. Attach IAM role with CloudWatch Agent policy to EC2 instances
2. Install CloudWatch Agent:
   ```bash
   wget https://s3.amazonaws.com/amazoncloudwatch-agent/amazon_linux/amd64/latest/amazon-cloudwatch-agent.rpm
   rpm -U ./amazon-cloudwatch-agent.rpm
   ```
3. Configure agent (example `/opt/aws/amazon-cloudwatch-agent/etc/amazon-cloudwatch-agent.json`):
   ```json
   {
     "metrics": {
       "namespace": "CWAgent",
       "metrics_collected": {
         "mem": {
           "measurement": [
             {
               "name": "mem_used_percent",
               "rename": "mem_used_percent",
               "unit": "Percent"
             }
           ],
           "metrics_collection_interval": 300
         },
         "disk": {
           "measurement": [
             {
               "name": "used_percent",
               "rename": "disk_used_percent",
               "unit": "Percent"
             }
           ],
           "metrics_collection_interval": 300,
           "resources": ["/"]
         }
       }
     }
   }
   ```
4. Start agent:
   ```bash
   /opt/aws/amazon-cloudwatch-agent/bin/amazon-cloudwatch-agent-ctl \
     -a fetch-config \
     -m ec2 \
     -s \
     -c file:/opt/aws/amazon-cloudwatch-agent/etc/amazon-cloudwatch-agent.json
   ```

#### 4. Disk Usage (`disk_high`)

Triggers when disk usage exceeds threshold. **Requires CloudWatch Agent**.

```json
{
  "disk_high": {
    "enabled": false,
    "threshold": 85,
    "path": "/",
    "fstype": "xfs",
    "description": "Disk usage percentage (requires CloudWatch Agent)"
  }
}
```

- **Metric**: `disk_used_percent` (CWAgent namespace)
- **Threshold**: Percentage (0-100)
- **Default**: 85%
- **Path**: Filesystem path to monitor (default: `/`)
- **FSType**: Filesystem type (default: `xfs`)
- **Requires**: CloudWatch Agent installed and configured

#### 5. Network Inbound (`network_in_high`)

Triggers when inbound network traffic exceeds threshold.

```json
{
  "network_in_high": {
    "enabled": false,
    "threshold": 500000000,
    "description": "Network inbound bytes (500MB default, adjust per instance type)"
  }
}
```

- **Metric**: `NetworkIn` (AWS/EC2 namespace)
- **Statistic**: `Sum` (total bytes over the period)
- **Threshold**: Total bytes per period (default: 500MB = 500,000,000 bytes over 5 minutes)
- **Default**: Disabled (requires per-instance tuning)
- **Requires**: None (built-in CloudWatch metric)

**Why disabled by default?**
- Network performance varies dramatically by instance type (t2.micro vs c5n.18xlarge)
- Default 500MB/5min threshold (≈1.67 MB/s average) is too low for most production workloads
- Normal operations (backups, log shipping, data sync) can trigger false alarms
- **Recommendation**: Enable only after establishing baseline traffic patterns for each instance type

**How to configure properly:**
1. Monitor actual NetworkIn metrics for 1-2 weeks in CloudWatch Console
2. Calculate P95 or P99 percentile for each instance type
3. Set threshold to 2-3× the P95 value to avoid false positives
4. Example thresholds by instance type (for 5-minute period):
   - t3.small: 100MB (≈333 KB/s avg)
   - m5.large: 1GB (≈3.3 MB/s avg)
   - c5n.xlarge: 5GB (≈16.7 MB/s avg)

**Important**: `NetworkIn` is a cumulative metric. The alarm uses `Statistic="Sum"` to calculate total bytes transferred during the evaluation period.

#### 6. Network Outbound (`network_out_high`)

Triggers when outbound network traffic exceeds threshold.

```json
{
  "network_out_high": {
    "enabled": false,
    "threshold": 500000000,
    "description": "Network outbound bytes (500MB default, adjust per instance type)"
  }
}
```

- **Metric**: `NetworkOut` (AWS/EC2 namespace)
- **Statistic**: `Sum` (total bytes over the period)
- **Threshold**: Total bytes per period (default: 500MB = 500,000,000 bytes over 5 minutes)
- **Default**: Disabled (requires per-instance tuning)
- **Requires**: None (built-in CloudWatch metric)

**Important**: `NetworkOut` is a cumulative metric. The alarm uses `Statistic="Sum"` to calculate total bytes transferred during the evaluation period.

#### 7. CPU Credit Balance (`cpu_credit_low`)

Triggers when CPU credit balance falls below threshold. **T-series instances only**.

```json
{
  "cpu_credit_low": {
    "enabled": false,
    "threshold": 50,
    "description": "CPU credit balance for T-series instances only"
  }
}
```

- **Metric**: `CPUCreditBalance` (AWS/EC2 namespace)
- **Statistic**: `Average` (average credit balance over the period)
- **Threshold**: Number of credits (default: 50)
- **Comparison**: `LessThanThreshold` (triggers when balance drops below threshold)
- **Default**: Disabled
- **Requires**: T-series instance type (t2, t3, t3a, t4g, etc.)
- **Note**: Only applicable to burstable performance instances

**How CPU Credits work:**
- T-series instances earn credits when CPU usage is below baseline
- Credits are consumed when CPU usage exceeds baseline
- When credits are depleted, CPU is capped at baseline performance
- Monitoring credit balance helps prevent performance degradation

**Recommended thresholds:**
- **50 credits**: Warning level (≈50 minutes of burst at baseline)
- **20 credits**: Critical level (≈20 minutes of burst at baseline)
- **10 credits**: Emergency level (immediate action required)

**Important**: Non-T-series instances don't have this metric. The alarm uses `TreatMissingData="notBreaching"` to avoid false alarms on non-burstable instances.

## Network Monitoring Use Cases

Network traffic monitoring helps detect security threats, cost anomalies, application bugs, performance issues, and business anomalies. This section provides practical configuration examples and guidance for different server types.

### Why Monitor Network Traffic?

Network monitoring detects:
- **Security threats**: DDoS attacks, data exfiltration, malware
- **Cost anomalies**: Unexpected data transfer charges
- **Application bugs**: Infinite loops, log explosions, cache failures
- **Performance issues**: Network bandwidth saturation
- **Business anomalies**: Bot attacks, misconfigured backups

### Configuration Examples by Server Type

#### Web Server (Public-Facing)

**Scenario**: Nginx/Apache serving web traffic
- Normal inbound: 50-100 MB/5min (user requests)
- Normal outbound: 200-500 MB/5min (serving pages/assets)

```json
{
  "network_in_high": {
    "enabled": true,
    "threshold": 1000000000,
    "description": "Alert on DDoS or unusual traffic spike (1GB/5min)"
  },
  "network_out_high": {
    "enabled": true,
    "threshold": 2000000000,
    "description": "Alert on excessive response traffic (2GB/5min)"
  }
}
```

**What this detects**:
- DDoS attack (inbound traffic spike)
- Data leak (outbound traffic spike)
- Misconfigured CDN (serving large files directly)

#### Database Server (Private)

**Scenario**: MySQL/PostgreSQL in private subnet
- Normal inbound: 10-20 MB/5min (queries from app servers)
- Normal outbound: 10-20 MB/5min (query results)

```json
{
  "network_in_high": {
    "enabled": true,
    "threshold": 200000000,
    "description": "Alert on unusual query volume (200MB/5min)"
  },
  "network_out_high": {
    "enabled": true,
    "threshold": 500000000,
    "description": "Alert on data exfiltration or large exports (500MB/5min)"
  }
}
```

**What this detects**:
- SQL injection attack (massive query volume)
- Data breach (exporting entire database)
- Runaway query (SELECT * without LIMIT)

#### API Server (Microservices)

**Scenario**: REST/GraphQL API serving internal services
- Normal inbound: 100-200 MB/5min (API requests)
- Normal outbound: 100-200 MB/5min (API responses)

```json
{
  "network_in_high": {
    "enabled": true,
    "threshold": 1000000000,
    "description": "Alert on API abuse or retry storms (1GB/5min)"
  },
  "network_out_high": {
    "enabled": true,
    "threshold": 1000000000,
    "description": "Alert on excessive response payloads (1GB/5min)"
  }
}
```

**What this detects**:
- Retry storm (client retrying failed requests)
- N+1 query problem (returning too much data)
- API abuse (malicious client hammering endpoints)

#### Log Aggregator / Monitoring Server

**Scenario**: Fluentd/Logstash collecting logs
- Normal inbound: 500 MB - 2 GB/5min (log ingestion)
- Normal outbound: 500 MB - 2 GB/5min (forwarding to S3/CloudWatch)

```json
{
  "network_in_high": {
    "enabled": true,
    "threshold": 5000000000,
    "description": "Alert on log explosion (5GB/5min)"
  },
  "network_out_high": {
    "enabled": true,
    "threshold": 5000000000,
    "description": "Alert on excessive log forwarding (5GB/5min)"
  }
}
```

**What this detects**:
- Application logging at DEBUG level in production
- Infinite error loop generating logs
- Log forwarding misconfiguration

#### Batch Processing / ETL Server

**Scenario**: Spark/Airflow processing large datasets
- Normal inbound: 5-10 GB/5min (downloading data)
- Normal outbound: 5-10 GB/5min (uploading results)

```json
{
  "network_in_high": {
    "enabled": true,
    "threshold": 20000000000,
    "description": "Alert on excessive data ingestion (20GB/5min)"
  },
  "network_out_high": {
    "enabled": true,
    "threshold": 20000000000,
    "description": "Alert on excessive data export (20GB/5min)"
  }
}
```

**What this detects**:
- ETL job running during business hours (should be off-peak)
- Infinite loop in data processing
- Misconfigured batch size

### How to Determine Your Baseline

#### Step 1: Monitor for 1-2 Weeks

View NetworkIn/NetworkOut metrics in CloudWatch Console:
- AWS Console → CloudWatch → Metrics → EC2 → Per-Instance Metrics
- Select: NetworkIn, NetworkOut
- Statistic: Sum
- Period: 5 minutes

#### Step 2: Calculate Percentiles

Example data (MB per 5 minutes):
```
50, 60, 55, 58, 62, 70, 65, 80, 90, 500 (spike)

P50 (median): 61 MB
P95: 90 MB
P99: 500 MB
```

#### Step 3: Set Threshold

Recommended: **P95 × 3 = 90 MB × 3 = 270 MB**

Why 3×?
- Allows for normal traffic spikes
- Reduces false positives
- Still catches real anomalies

#### Step 4: Adjust Based on Instance Type

| Instance Type | Network Baseline | Recommended Threshold (5min) |
|---------------|------------------|------------------------------|
| t3.micro      | 5 Gbps           | 100 MB - 500 MB              |
| t3.small      | 5 Gbps           | 200 MB - 1 GB                |
| t3.medium     | 5 Gbps           | 500 MB - 2 GB                |
| m5.large      | 10 Gbps          | 1 GB - 5 GB                  |
| c5n.xlarge    | 25 Gbps          | 5 GB - 20 GB                 |
| c5n.18xlarge  | 100 Gbps         | 50 GB - 200 GB               |

### Real-World Example: Cost Savings

**Case Study: Misconfigured Backup Script**

Before monitoring:
```
Instance: m5.large
Backup script runs every 5 minutes (should be daily)
Each backup: 10 GB upload to S3
Daily cost: 10 GB × 288 runs × $0.09/GB = $259/day
Monthly cost: $7,770 ⚠️
```

After enabling network_out_high:
```json
{
  "network_out_high": {
    "enabled": true,
    "threshold": 2000000000  // 2GB per 5 minutes
  }
}
```

Result:
- Alarm triggered within 5 minutes
- Issue identified and fixed in 1 hour
- Cost savings: $7,770 - $32 = $7,738/month

### Common Pitfalls

#### Setting Threshold Too Low

```json
{
  "network_out_high": {
    "threshold": 10000000  // 10MB - TOO LOW!
  }
}
```

Problem: Normal traffic triggers alarms constantly (false positives)

#### Using Same Threshold for All Instances

```json
{
  "network_in_high": {
    "threshold": 500000000  // Same for t3.micro and c5n.18xlarge
  }
}
```

Problem:
- Too high for small instances (won't catch issues)
- Too low for large instances (too many false alarms)

#### Correct Approach: Per-Instance Configuration

Consider implementing per-instance-type logic in `deploy.py`:

```python
instance_type = inst.get('InstanceType', 't3.medium')

if instance_type.startswith('t3.micro'):
    threshold = 100000000  # 100MB
elif instance_type.startswith('t3.small'):
    threshold = 200000000  # 200MB
elif instance_type.startswith('m5.large'):
    threshold = 1000000000  # 1GB
else:
    threshold = 500000000  # Default 500MB
```

### When to Enable Network Monitoring

**Enable when**:
- Instance handles sensitive data (security)
- Instance has public IP (DDoS risk)
- High data transfer costs (cost control)
- Critical production workload (reliability)

**Disable when**:
- Development/test environment (low risk)
- Highly variable traffic patterns (too many false alarms)
- Already monitored by application-level metrics

**Key takeaway**: Network monitoring is about detecting **anomalies**, not absolute values. Set thresholds based on **your baseline**, not arbitrary numbers.

## Customization

### Change Aggregation Window

Edit `config.json`:

```json
{
  "aggregation_window_minutes": 10
}
```

Then redeploy:

```bash
python deploy.py
```

The EventBridge rule will be updated to trigger every 10 minutes.

### Add More Recipients

Edit `config.json`:

```json
{
  "notification_emails": [
    "ops-team@example.com",
    "manager@example.com",
    "cto@example.com"
  ]
}
```

Then redeploy. You'll receive new SNS subscription confirmation emails.

### Filter Instances Differently

By default, the solution monitors instances tagged with `Monitor=true`. To change:

```json
{
  "ec2_filter_tag_key": "Environment",
  "ec2_filter_tag_value": "production"
}
```

This will monitor instances tagged with `Environment=production`.

### Enable Memory and Disk Monitoring

1. Install CloudWatch Agent on EC2 instances (see section 3 above)
2. Edit `config.json`:
   ```json
   {
     "memory_high": { "enabled": true, "threshold": 85 },
     "disk_high": { "enabled": true, "threshold": 85 }
   }
   ```
3. Redeploy:
   ```bash
   python deploy.py
   ```

## Troubleshooting

### Issue: No emails received after deployment

**Possible causes**:
1. SNS subscription not confirmed
2. Alarms not triggering
3. Lambda function not executing

**Solutions**:
1. Check email inbox for SNS confirmation emails and click the confirmation link
2. Verify instances are tagged correctly:
   ```bash
   aws ec2 describe-instances --filters "Name=tag:Monitor,Values=true" --region ap-northeast-1
   ```
3. Check Lambda logs:
   ```bash
   aws logs tail /aws/lambda/ec2-alarm-aggregator-aggregator --follow --region ap-northeast-1
   ```

### Issue: Received "recovered" email immediately after first deployment

**This is normal behavior and expected on first deployment.**

**Why this happens**:
- When CloudWatch Alarms are first created, they start in `INSUFFICIENT_DATA` state (no metrics yet)
- After 5-15 minutes, once enough data points are collected, alarms transition to `OK` state
- This `INSUFFICIENT_DATA → OK` transition triggers the `OKActions`, sending a "recovered" notification
- You'll see one "recovered" notification per alarm (e.g., 4 instances × 7 alarm types = 28 recovered notifications)

**What it means**:
- ✅ Your alarm system is working correctly
- ✅ All instances are healthy (no actual problems)
- ✅ This is a one-time occurrence during initial deployment

**After this first email**:
- You'll only receive emails when alarms actually trigger (real problems)
- Future "recovered" emails mean a real alarm has returned to OK state (problem resolved)

**Example of first deployment email**:
```
🟢 ALARMS RECOVERED (28)
----------------------------------------

  Instance: web-server-01 (i-0abc123def)
    - Metric: CPUUtilization (recovered)
      Time: 2026-02-07T10:15:00.000+0000
    - Metric: StatusCheckFailed (recovered)
      Time: 2026-02-07T10:15:30.000+0000
    ...
```

This confirms all alarms are now active and monitoring your instances.

### Issue: Alarms created but not triggering

**Possible causes**:
1. Metrics not being published
2. Threshold too high
3. Evaluation period too long

**Solutions**:
1. Check CloudWatch metrics in AWS Console:
   - Go to CloudWatch → Metrics → EC2
   - Verify metrics are being published for your instances
2. Lower the threshold temporarily to test:
   ```json
   { "cpu_high": { "threshold": 10 } }
   ```
3. Reduce evaluation periods:
   ```json
   { "alarm_evaluation_periods": 1 }
   ```

### Issue: Memory/Disk alarms not working

**Possible causes**:
1. CloudWatch Agent not installed
2. Agent not configured correctly
3. Agent not running

**Solutions**:
1. Verify agent is installed:
   ```bash
   sudo /opt/aws/amazon-cloudwatch-agent/bin/amazon-cloudwatch-agent-ctl \
     -a query -m ec2 -c default -s
   ```
2. Check agent logs:
   ```bash
   tail -f /opt/aws/amazon-cloudwatch-agent/logs/amazon-cloudwatch-agent.log
   ```
3. Restart agent:
   ```bash
   sudo /opt/aws/amazon-cloudwatch-agent/bin/amazon-cloudwatch-agent-ctl \
     -a stop -m ec2
   sudo /opt/aws/amazon-cloudwatch-agent/bin/amazon-cloudwatch-agent-ctl \
     -a start -m ec2
   ```

### Issue: Deployment fails with permission error

**Possible causes**:
1. AWS credentials not configured
2. IAM user lacks required permissions

**Solutions**:
1. Verify credentials:
   ```bash
   aws sts get-caller-identity
   ```
2. Ensure IAM user has permissions for: EC2, CloudWatch, SNS, Lambda, DynamoDB, EventBridge, IAM

### Issue: Cleanup fails to delete resources

**Possible causes**:
1. `.deployment_state.json` file missing or corrupted
2. Resources manually modified in AWS Console

**Solutions**:
1. Manually delete resources:
   ```bash
   # Delete alarms
   aws cloudwatch describe-alarms --alarm-name-prefix ec2-alarm-aggregator \
     --region ap-northeast-1 --query 'MetricAlarms[].AlarmName' \
     --output text | xargs -I {} aws cloudwatch delete-alarms \
     --alarm-names {} --region ap-northeast-1

   # Delete Lambda function
   aws lambda delete-function --function-name ec2-alarm-aggregator-aggregator \
     --region ap-northeast-1

   # Delete SNS topics
   aws sns delete-topic --topic-arn arn:aws:sns:ap-northeast-1:123456789012:ec2-alarm-aggregator-alarm-aggregator
   aws sns delete-topic --topic-arn arn:aws:sns:ap-northeast-1:123456789012:ec2-alarm-aggregator-email-notification

   # Delete DynamoDB table
   aws dynamodb delete-table --table-name ec2-alarm-aggregator-alarm-cache \
     --region ap-northeast-1

   # Delete EventBridge rule
   aws events delete-rule --name ec2-alarm-aggregator-aggregation-trigger \
     --region ap-northeast-1

   # Delete IAM role
   aws iam delete-role-policy --role-name ec2-alarm-aggregator-lambda-role \
     --policy-name ec2-alarm-aggregator-lambda-policy
   aws iam delete-role --role-name ec2-alarm-aggregator-lambda-role
   ```

## Limitations

- SNS email subject is limited to 100 characters
- SNS email body is limited to 256 KB
- DynamoDB TTL cleanup is eventually consistent (may take up to 48 hours, but Lambda deletes items immediately after processing)
- Lambda timeout is set to 300 seconds (5 minutes), sufficient for fleets up to 2000+ instances
- CloudWatch Alarms are limited to 5,000 per account (soft limit, can be increased)
- EventBridge rules are limited to 100 targets per rule

## Cost Estimation

For 100 instances with 2 alarms each (200 alarms total), aggregating every 5 minutes:

| Service | Usage | Cost/Month |
|---------|-------|-----------|
| CloudWatch Alarms | 200 alarms | $10.00 |
| SNS | ~8,640 publishes/month | $0.50 |
| Lambda | ~8,640 invocations, 1s each | $0.18 |
| DynamoDB | ~8,640 writes, 1KB each | $0.50 |
| EventBridge | ~8,640 rules | $0.10 |
| **Total** | | **~$11.28/month** |

Costs vary by region. See [AWS Pricing](https://aws.amazon.com/pricing/) for details.

## License

This project is provided as-is for reference purposes. See disclaimer above.
