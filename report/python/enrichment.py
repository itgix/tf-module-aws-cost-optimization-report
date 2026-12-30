"""Optional monthly history and bounded, read-only Bedrock commentary."""

import datetime as dt
import json
import logging
import re
from collections import Counter
from decimal import Decimal, InvalidOperation

from botocore.exceptions import BotoCoreError, ClientError

LOG = logging.getLogger(__name__)
UNSAFE_ADVICE = re.compile(r"[\d$%<>*#`|\u00a3\u20ac]|https?:|www\.|\b(?:USD|EUR|dollars?|euros?)\b", re.I)


def previous_report(s3, bucket, month):
    key = f"monthly/{month}.json"
    objects = s3.list_objects_v2(Bucket=bucket, Prefix=key, MaxKeys=1)
    if not any(obj["Key"] == key for obj in objects.get("Contents", [])):
        return None
    with s3.get_object(Bucket=bucket, Key=key)["Body"] as body:
        previous = json.load(body)
    if not isinstance(previous, dict) or previous.get("version") != 1 or previous.get("month") != month:
        raise ValueError("Invalid monthly findings")
    return previous


def progress(previous, current):
    if previous is None:
        return "No previous month on file. Establishing a baseline."
    common = set(previous["scopes"]).intersection(current["scopes"])
    if not common:
        return "No comparable successful scans."

    def identities(report):
        return {(f["scope"], f.get("account"), f.get("region"), f["category"], f["resource"], f.get("change"))
                for f in report["findings"] if f["scope"] in common}

    before, after = identities(previous), identities(current)
    message = (f"Comparable scans: {len(after - before)} new, {len(before & after)} recurring, "
               f"{len(before - after)} no longer observed. Disappearance does not prove savings.")
    if ("Hub" in common and current.get("currency") and current["currency"] == previous.get("currency")
            and current.get("savings") is not None and previous.get("savings") is not None):
        delta = Decimal(str(current["savings"])) - Decimal(str(previous["savings"]))
        message += f" Change in estimated monthly opportunity: {delta:+,.2f} {current['currency']}."
    return message


def history(session, bucket, report):
    start = dt.date.fromisoformat(report["month"] + "-01")
    previous = (start - dt.timedelta(days=1)).strftime("%Y-%m")
    latest = (dt.date.fromisoformat(report["as_of"]).replace(day=1) - dt.timedelta(days=1)).strftime("%Y-%m")
    if latest != report["month"]:
        return "Historical rerun: current recommendations were not recorded against a past month."
    from botocore.config import Config

    s3 = session.client("s3", config=Config(connect_timeout=2, read_timeout=6, retries={"total_max_attempts": 1}))
    try:
        message = progress(previous_report(s3, bucket, previous), report)
    except (ClientError, BotoCoreError, ValueError, KeyError, TypeError, InvalidOperation):
        LOG.exception("Could not compare monthly findings")
        message = "Comparison unavailable. Check previous history and S3 read access."
    snapshot = {key: report[key] for key in ("month", "as_of", "scopes", "findings", "savings", "currency", "realized")}
    s3.put_object(Bucket=bucket, Key=f"monthly/{report['month']}.json",
                  Body=json.dumps({"version": 1, **snapshot}).encode(),
                  ContentType="application/json", ServerSideEncryption="AES256")
    return message


def advice(session, model, findings):
    from botocore.config import Config

    # Only send aggregated types and flags, never resource names, IDs, tags or AWS descriptions.
    groups = Counter((f["category"], f.get("change"), f.get("effort"), f.get("restart"), f.get("rollback"), f["action"])
                     for f in findings)
    facts = [dict(category=category, change=change, effort=effort, restart=restart, rollback=rollback,
                  review=review, count=count)
             for (category, change, effort, restart, rollback, review), count in list(groups.items())[:15]]
    categories = list(dict.fromkeys(fact["category"] for fact in facts))
    client = session.client("bedrock-runtime", config=Config(
        connect_timeout=3, read_timeout=35, retries={"total_max_attempts": 1}))
    response = client.converse(
        modelId=model,
        system=[{"text": (
            "You are a FinOps reviewer. The supplied review categories are already in priority order; keep it. "
            'Return only JSON shaped as {"steps": [{"category": "...", "check": "..."}]} with at most four steps. '
            "Copy each category exactly from the input. Each check is one short plain sentence naming what to "
            "verify, the tradeoff or the owner to involve. Do not infer causes, workloads or actual waste. "
            "No numbers, prices, savings claims, links, commands, markdown, deletions or purchases. "
            "Preserve compliance and backups."
        )}],
        messages=[{"role": "user", "content": [{"text": json.dumps(facts)}]}],
        inferenceConfig={"maxTokens": 2000},
    )
    blocks = response.get("output", {}).get("message", {}).get("content", [])
    text = " ".join(block["text"] for block in blocks if "text" in block).strip()
    if response.get("stopReason") != "end_turn":
        raise ValueError("Incomplete advisory response")
    steps = json.loads(text[text.find("{"):text.rfind("}") + 1])["steps"]
    if not isinstance(steps, list) or not 1 <= len(steps) <= 4:
        raise ValueError("Invalid advisory steps")
    result = []
    for step in steps:
        category, check = step["category"], step["check"].strip()
        if (category not in categories or not 1 <= len(check) <= 240
                or UNSAFE_ADVICE.search(re.sub(r"\b(?:EC2|S3|IPv4)\b", "", check, flags=re.I))):
            raise ValueError("Invalid advisory step")
        result.append((category, check))
    return sorted(result, key=lambda step: categories.index(step[0]))


def enrich(session, report, bucket, model):
    if bucket:
        try:
            report["progress"] = history(session, bucket, report)
        except (ClientError, BotoCoreError):
            LOG.exception("Could not store monthly findings")
            report["gaps"].append("History unavailable. Check S3 access and bucket configuration.")
    if model and report["findings"]:
        try:
            report["advice"] = advice(session, model, report["findings"])
        except (ClientError, BotoCoreError, ValueError, KeyError, TypeError, AttributeError):
            LOG.exception("Bedrock advisory unavailable; sending standard report")
            report["gaps"].append("AI commentary unavailable. Showing standard recommendations.")
