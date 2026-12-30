"""Send a monthly, read-only AWS cost analysis for this organization."""

import calendar
import datetime as dt
import html
import json
import logging
import os
from collections import defaultdict
from decimal import Decimal

from botocore.exceptions import BotoCoreError, ClientError

from enrichment import enrich
from findings import analyze

LOG = logging.getLogger()
LOG.setLevel(logging.INFO)
MAX_ROWS = 30
EXCLUDE_ADJUSTMENTS = {"Not": {"Dimensions": {"Key": "RECORD_TYPE", "Values": ["Credit", "Refund"]}}}


def month_bounds(event, today=None):
    month = event.get("month") if event else None
    today = today or dt.datetime.now(dt.timezone.utc).date()
    if month:
        start = dt.datetime.strptime(month, "%Y-%m").date()
        if month != start.strftime("%Y-%m"):
            raise ValueError("month must have the format YYYY-MM")
    else:
        start = today.replace(day=1) - dt.timedelta(days=1)
        start = start.replace(day=1)
    if start >= today.replace(day=1):
        raise ValueError("Select a completed calendar month")
    end = (start + dt.timedelta(days=calendar.monthrange(start.year, start.month)[1]))
    return start, end


def responses(client, operation, **kwargs):
    if client.can_paginate(operation):
        yield from client.get_paginator(operation).paginate(**kwargs)
        return
    tokens = {"get_cost_and_usage": "NextPageToken", "get_savings_plans_coverage": "NextToken"}
    token_key = tokens[operation]
    while True:
        page = getattr(client, operation)(**kwargs)
        yield page
        token = page.get(token_key)
        if not token:
            break
        kwargs[token_key] = token


def pages(client, operation, result_key, **kwargs):
    for page in responses(client, operation, **kwargs):
        yield from page.get(result_key, [])


def costs(ce, start, end, key, kind="DIMENSION", cost_filter=EXCLUDE_ADJUSTMENTS):
    request = {
        "TimePeriod": {"Start": start.isoformat(), "End": end.isoformat()},
        "Granularity": "MONTHLY",
        "Metrics": ["UnblendedCost"],
        "GroupBy": [{"Type": kind, "Key": key}],
        "Filter": cost_filter,
    }
    values = defaultdict(Decimal)
    estimated = False
    currency = None
    for page in responses(ce, "get_cost_and_usage", **request):
        for period in page.get("ResultsByTime", []):
            estimated |= period.get("Estimated", False)
            for group in period.get("Groups", []):
                metric = group["Metrics"]["UnblendedCost"]
                unit = metric["Unit"]
                if currency is not None and unit != currency:
                    raise ValueError("Cost Explorer returned mixed currencies")
                currency = unit
                label = group["Keys"][0]
                if kind == "TAG":
                    label = label.partition("$")[2] or "(untagged)"
                values[label] += Decimal(metric["Amount"])
    return sorted(values.items(), key=lambda row: row[1], reverse=True), currency or "USD", estimated


def optional(label, fn):
    try:
        return {"data": fn(), "error": None}
    except ValueError as exc:
        LOG.exception("Invalid data for %s", label)
        return {"data": None, "error": f"{label} unavailable: {exc}"}
    except (ClientError, BotoCoreError) as exc:
        LOG.exception("Unable to collect %s", label)
        code = exc.response.get("Error", {}).get("Code", type(exc).__name__) if isinstance(exc, ClientError) else type(exc).__name__
        return {"data": None, "error": f"{label} unavailable ({code}); check permissions, enrollment and service availability."}


def allocation_tags(ce, start, end, keys):
    if not keys:
        return {}
    active = {
        item["TagKey"]
        for item in pages(ce, "list_cost_allocation_tags", "CostAllocationTags", Status="Active")
    }
    result = {}
    for key in keys:
        if key not in active:
            result[key] = {"data": None, "error": f"Cost allocation tag '{key}' is not active."}
        else:
            result[key] = optional(f"Tag {key}", lambda key=key: dict(
                zip(("values", "currency"), costs(ce, start, end, key, "TAG")[:2])))
    return result


def commitments(ce, start, end):
    period = {"Start": start.isoformat(), "End": end.isoformat()}

    def savings_plans():
        try:
            total = ce.get_savings_plans_utilization(TimePeriod=period).get("Total", {})
        except ClientError as exc:
            # Cost Explorer reports DataUnavailable when the organization has no Savings Plans.
            if exc.response.get("Error", {}).get("Code") != "DataUnavailableException":
                raise
            return {}
        return {**total.get("Utilization", {}), **total.get("Savings", {})}

    return {
        "RI utilization": optional("RI utilization", lambda: ce.get_reservation_utilization(TimePeriod=period).get("Total", {})),
        "RI coverage": optional("RI coverage", lambda: ce.get_reservation_coverage(TimePeriod=period).get("Total", {}).get("CoverageHours", {})),
        "Savings Plans utilization": optional("Savings Plans utilization", savings_plans),
        "Savings Plans coverage": optional("Savings Plans coverage", lambda: list(pages(ce, "get_savings_plans_coverage", "SavingsPlansCoverages", TimePeriod=period))),
    }


def optimization(hub):
    enrollment = optional("Hub enrollment", lambda: hub.list_enrollment_statuses(includeOrganizationInfo=True))
    items = optional("Hub recommendations", lambda: list(pages(
        hub, "list_recommendations", "items", includeAllRecommendations=False)))
    totals = optional("Hub savings", lambda: hub.list_recommendation_summaries(groupBy="ResourceType"))
    recommendations = items["data"] or []
    summary = totals["data"] or {}
    recommendations.sort(key=lambda item: item.get("estimatedMonthlySavings") or 0, reverse=True)
    return {
        "recommendations": recommendations,
        "deduplicated_savings": summary.get("estimatedTotalDedupedSavings"),
        "currency": summary.get("currencyCode"),
        "all_members": (enrollment["data"] or {}).get("includeMemberAccounts", False),
        "errors": [r["error"] for r in (enrollment, items, totals) if r["error"]],
        "listed": items["error"] is None,
    }


def comparison(ce, start, end):
    if not hasattr(ce, "get_cost_comparison_drivers"):
        raise ValueError("update the Lambda AWS SDK.")
    previous = (start - dt.timedelta(days=1)).replace(day=1)
    return ce.get_cost_comparison_drivers(
        BaselineTimePeriod={"Start": previous.isoformat(), "End": start.isoformat()},
        ComparisonTimePeriod={"Start": start.isoformat(), "End": end.isoformat()},
        MetricForComparison="UnblendedCost", Filter=EXCLUDE_ADJUSTMENTS,
        GroupBy=[{"Type": "DIMENSION", "Key": "LINKED_ACCOUNT"}], MaxResults=10,
    ).get("CostComparisonDrivers", [])


def inventory(session, account, regions, payer, prefix):
    if account["Id"] == payer:
        member = session
    else:
        response = session.client("sts").assume_role(
            RoleArn=f"arn:aws:iam::{account['Id']}:role/{prefix}-cost-report-reader",
            RoleSessionName="cost-optimization-report",
        )
        import boto3
        credentials = response["Credentials"]
        member = boto3.Session(
            aws_access_key_id=credentials["AccessKeyId"],
            aws_secret_access_key=credentials["SecretAccessKey"],
            aws_session_token=credentials["SessionToken"],
        )
    result = []
    for region in regions:
        def scan_volumes():
            ec2 = member.client("ec2", region_name=region)
            return [(v["VolumeId"], v["Size"]) for v in pages(
                ec2, "describe_volumes", "Volumes", Filters=[{"Name": "status", "Values": ["available"]}])]

        def scan_snapshots():
            ec2 = member.client("ec2", region_name=region)
            snapshots = pages(ec2, "describe_snapshots", "Snapshots", OwnerIds=["self"])
            return [(s["SnapshotId"], s["StartTime"].date().isoformat())
                    for s in sorted(snapshots, key=lambda x: x["StartTime"])
                    if not any(tag["Key"].startswith(("aws:backup:", "aws:dlm:")) for tag in s.get("Tags", []))
                    and not s.get("Description", "").startswith(("Created by CreateImage", "Created by AWS Backup"))]

        def scan_addresses():
            ec2 = member.client("ec2", region_name=region)
            return [a["AllocationId"] for a in ec2.describe_addresses().get("Addresses", [])
                    if a.get("AllocationId") and not a.get("AssociationId") and not a.get("NetworkInterfaceId")]

        def scan_logs():
            logs = member.client("logs", region_name=region)
            return [(g["logGroupName"], g.get("storedBytes")) for g in pages(logs, "describe_log_groups", "logGroups")
                    if "retentionInDays" not in g]

        label = f"{account['Id']} / {region}"
        result.append({"error": None, "data": {
            "account": account["Id"], "name": account["Name"], "region": region,
            "volumes": optional(f"Volumes {label}", scan_volumes),
            "snapshots": optional(f"Snapshots {label}", scan_snapshots),
            "addresses": optional(f"Elastic IPs {label}", scan_addresses),
            "no_retention": optional(f"Log groups {label}", scan_logs),
        }})
    return result


def collect(session, start, end, tag_keys, regions, payer, prefix):
    ce = session.client("ce", region_name="us-east-1")
    drivers = optional("Cost drivers", lambda: comparison(ce, start, end))
    tags = optional("Cost allocation tags", lambda: allocation_tags(ce, start, end, tag_keys))
    organizations = optional("Organization accounts", lambda: list(pages(session.client("organizations"), "list_accounts", "Accounts")))
    inventories = []
    if organizations["data"] is not None:
        for account in organizations["data"]:
            if account.get("State", account.get("Status")) != "ACTIVE":
                continue
            account_inventory = optional(f"Assume inventory role for {account['Id']}", lambda account=account: inventory(session, account, regions, payer, prefix))
            inventories.extend(account_inventory["data"] if account_inventory["data"] is not None else [account_inventory])
    return {
        "start": start, "end": end, "regions": regions, "drivers": drivers,
        "tags": tags, "organizations": organizations, "inventory": inventories,
        "commitments": commitments(ce, start, end),
        "optimization": optional("Cost Optimization Hub", lambda: optimization(session.client("cost-optimization-hub", region_name="us-east-1"))),
    }


def render(report, project):
    esc = lambda value: html.escape(str(value))
    month = dt.date.fromisoformat(report["month"] + "-01").strftime("%B %Y")
    subject = f"[{project}] FinOps actions - {month}"
    sections = []
    text = [subject]

    def section(title, columns, rows, note=""):
        rows = list(rows)
        visible = rows[:MAX_ROWS]
        text.extend(["", title, note, " | ".join(columns)])
        text.extend(" | ".join(str(value) for value in row) for row in visible)
        if len(rows) > MAX_ROWS:
            text.append(f"Showing {MAX_ROWS} of {len(rows)} rows.")
        if not rows:
            text.append("No entries returned.")
        header = "".join(f"<th style='text-align:left;padding:8px;border-bottom:2px solid #d5dbdb'>{esc(c)}</th>" for c in columns)
        body = "".join("<tr>" + "".join(f"<td style='padding:6px;border-bottom:1px solid #eaeded'>{esc(v)}</td>" for v in row) + "</tr>" for row in visible)
        suffix = f"Showing {MAX_ROWS} of {len(rows)} rows." if len(rows) > MAX_ROWS else ""
        if not rows:
            body = f"<tr><td colspan='{len(columns)}'>No entries returned.</td></tr>"
        sections.append(f"<h2 style='font-size:16px;margin:28px 0 8px'>{esc(title)}</h2><p>{esc(note)}</p><table style='width:100%;border-collapse:collapse;font-size:14px'><thead><tr>{header}</tr></thead><tbody>{body}</tbody></table><p>{esc(suffix)}</p>")

    def amount(value, currency):
        if value is None or not currency:
            return "Not estimated"
        return f"{Decimal(str(value)):,.2f} {currency}"

    def location(item):
        account = item.get("account")
        name = report["accounts"].get(account)
        label = f"{name} ({account})" if name else account
        return " / ".join(filter(None, (label, item.get("region"), item["resource"])))

    findings = report["findings"]
    recommendations = [f for f in findings if f["scope"] == "Hub"]
    hub_count = len(recommendations) if report["hub_listed"] else "Unavailable"
    total = report["savings"]
    summary = [
        ("Estimated monthly savings", amount(total, report["currency"])),
        ("Hub recommendations / other checks flagged", f"{hub_count} / {len(findings) - len(recommendations)}"),
        ("Inventory coverage", report["coverage"]),
    ]
    if total is not None and report["currency"]:
        summary.insert(1, ("Annualized at current usage", amount(Decimal(str(total)) * 12, report["currency"])))
    if report.get("progress"):
        summary.append(("Since last month", report["progress"]))
    section("Priorities", ["Measure", "Result"], summary,
            f"Current as of {report['as_of']}. Only Cost Optimization Hub's deduplicated forecast is included. "
            "Individual estimates can overlap. Review with owners before making changes.")
    if report.get("advice"):
        section("AI-assisted review", ["Step", "Category", "Suggested check"],
                [(step, category, check) for step, (category, check) in enumerate(report["advice"], 1)],
                "Bedrock commentary, not verified measurements. Check the evidence below.")
    if recommendations:
        section("Ranked opportunities", ["Account / Region / resource", "Evidence", "Monthly estimate", "Effort", "Next step"],
                [(location(f), f["evidence"], amount(f["savings"], f["currency"]), f["effort"], f["action"])
                 for f in recommendations], "Highest estimated savings first. Validate headroom and maintenance windows.")

    reviews = defaultdict(list)
    for item in findings:
        if item["scope"] != "Hub":
            reviews[item["category"]].append((location(item), item["evidence"], item["action"]))
    for category, rows in reviews.items():
        note = (f"{month}: services that increased by at least one currency unit, from the first ten comparisons "
                "with the prior month. Increases are not savings." if category == "Cost increase"
                else "Review candidates, not confirmed waste.")
        if len({row[2] for row in rows}) == 1:
            section(category, ["Scope", "Evidence"], [row[:2] for row in rows], f"{note} {rows[0][2]}")
        else:
            section(category, ["Scope", "Evidence", "Next step"], rows, note)
    if not findings:
        section("Review", ["Outcome"], [("No findings from available sources. Check coverage before drawing conclusions.",)])

    def percentage(data, key):
        value = data.get(key)
        return f"{value}%" if value is not None else "not available"

    commit = report["commitments"]
    commit_rows = []
    for label, item in commit.items():
        if item["error"]:
            continue
        elif label == "RI utilization":
            if Decimal(str(item["data"].get("PurchasedHours", "0"))) == 0:
                commit_rows.append((label, "No RI commitment hours reported"))
            else:
                commit_rows.extend([
                    (label, percentage(item["data"], "UtilizationPercentage")),
                    ("RI unused hours", item["data"].get("UnusedHours", "not available")),
                ])
        elif label == "RI coverage":
            if Decimal(str(item["data"].get("TotalRunningHours", "0"))) == 0:
                commit_rows.append((label, "No running instance hours reported"))
            else:
                commit_rows.append((label, percentage(item["data"], "CoverageHoursPercentage")))
        elif label == "Savings Plans utilization":
            if Decimal(str(item["data"].get("TotalCommitment", "0"))) == 0:
                commit_rows.append((label, "No Savings Plans commitment reported"))
            else:
                commit_rows.extend([(label, percentage(item["data"], "UtilizationPercentage")), ("Savings Plans unused commitment", item["data"].get("UnusedCommitment", "not available"))])
        else:
            for entry in item["data"]:
                coverage = entry.get("Coverage", {})
                if (Decimal(str(coverage.get("TotalCost", "0"))) == 0
                        and Decimal(str(coverage.get("SpendCoveredBySavingsPlans", "0"))) == 0):
                    commit_rows.append((label, "No cost or Savings Plans-covered spend reported"))
                else:
                    commit_rows.append((label, percentage(coverage, "CoveragePercentage")))
            if not item["data"]:
                commit_rows.append((label, "No coverage data returned"))
    commit_rows.extend((name, amount(value, "USD")) for name, value in report["realized"].items())
    if commit_rows:
        section("Reserved Instances and Savings Plans", ["Metric", "Value"], commit_rows,
                f"{month} only. Historical commitment savings are not attributed to report actions. "
                "Right-size workloads before evaluating new purchases.")
    if report["gaps"]:
        section("Coverage gaps", ["Unavailable or incomplete"], [(gap,) for gap in report["gaps"]])
    body = f"""<!DOCTYPE html><html lang="en"><head><meta charset="utf-8"><title>{esc(subject)}</title></head>
<body style="margin:0;padding:24px;background:#f2f3f3;font-family:Arial,Helvetica,sans-serif;color:#16191f">
<div style="max-width:900px;margin:0 auto;background:#fff;border-radius:6px;overflow:hidden">
<div style="background:#232f3e;color:#fff;padding:20px 24px"><div style="font-size:13px;color:#d5dbdb">Monthly FinOps actions</div><h1 style="font-size:24px;margin:4px 0">{esc(project)}</h1><div>{esc(month)}</div></div>
<div style="padding:20px 24px">{''.join(sections)}</div></div></body></html>"""
    return subject, "\n".join(text), body


def handler(event, context):
    import boto3
    start, end = month_bounds(event)
    session = boto3.Session()
    raw = collect(session, start, end, json.loads(os.environ["TAG_KEYS"]), json.loads(os.environ["REGIONS"]),
                  os.environ["PAYER_ACCOUNT_ID"], os.environ["ROLE_PREFIX"])
    report = analyze(raw)
    if context is not None and context.get_remaining_time_in_millis() < 90000:
        LOG.warning("Skipping optional enrichment to reserve time for SES")
        report["gaps"].append("Skipped optional enrichment to reserve time for delivery.")
    else:
        enrich(session, report, os.environ.get("HISTORY_BUCKET"), os.environ.get("AI_MODEL"))
    subject, text, body = render(report, os.environ.get("PROJECT_NAME", "AWS"))
    session.client("sesv2").send_email(
        FromEmailAddress=os.environ["SENDER"],
        Destination={"ToAddresses": [r.strip() for r in os.environ["RECIPIENTS"].split(",") if r.strip()]},
        Content={"Simple": {"Subject": {"Data": subject, "Charset": "UTF-8"}, "Body": {
            "Text": {"Data": text, "Charset": "UTF-8"}, "Html": {"Data": body, "Charset": "UTF-8"},
        }}},
    )
    LOG.info("Sent cost optimization report for %s", start.strftime("%Y-%m"))
    return {"month": start.strftime("%Y-%m"), "inventory_scopes": len(raw["inventory"]),
            "findings": len(report["findings"]), "ai_assisted": bool(report.get("advice"))}
