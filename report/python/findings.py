"""Derive review actions from AWS evidence. Only Hub supplies forecast savings."""

import datetime as dt
from decimal import ROUND_DOWN, Decimal

# Log groups below this size are summarized per account and Region instead of listed.
LOG_DETAIL_GIB = 1


def dimensions(selector):
    result = selector.get("Dimensions", {})
    if result.get("Values"):
        yield result["Key"], result["Values"][0]
    for clause in selector.get("And", []):
        yield from dimensions(clause)


def driver_advice(service, usages):
    service, usage = service.lower(), " ".join(usages).lower()
    if "bedrock" in service or "tokens" in usage:
        return ("Identify the calling applications and owners. Evaluate smaller models for routine tasks, "
                "prompt-cache reuse and per-application usage limits.")
    if "network firewall" in service:
        return ("Confirm with security owners which firewall endpoints are still required. "
                "Endpoints bill per hour while they exist, including temporary test deployments.")
    if service == "aws config" or "configurationitem" in usage:
        return ("Review recorder scope and frequency with compliance owners. Periodic recording or excluding "
                "high-churn resource types can reduce recorded items.")
    if "natgateway" in usage:
        return "Check traffic destinations and evaluate gateway endpoints for eligible S3 or DynamoDB traffic."
    if "dataprocessing" in usage or "ingestion" in usage or "dataprocessed" in usage:
        return "Identify the largest producers and check for duplicated ingestion. Preserve audit requirements."
    if any(term in usage for term in ("transfer", "transitgateway", "vpcendpoint")):
        return "Trace the billed traffic path and review cross-zone routing and endpoint utilization."
    if "boxusage" in usage:
        return "Check runtime and utilization. Evaluate off-hours scheduling for eligible non-production workloads."
    return "Check recent deployments, usage and pricing changes with the workload owner before acting."


def analyze(raw):
    today = dt.datetime.now(dt.timezone.utc).date()
    findings = []
    gaps = []
    scopes = []

    def read(result):
        if result["error"]:
            gaps.append(result["error"])
        return result["data"]

    def add(scope, category, resource, evidence, action, **fields):
        findings.append(dict(scope=scope, category=category, resource=resource,
                             evidence=evidence, action=action, **fields))

    hub = read(raw["optimization"]) or {}
    gaps.extend(hub.get("errors", []))
    if hub and not hub["all_members"]:
        gaps.append("Organization-wide Hub enrollment not confirmed. Recommendations may be incomplete.")
    if hub.get("listed") and hub["all_members"]:
        scopes.append("Hub")
    covered = set()
    for row in hub.get("recommendations", []):
        account, region = row.get("accountId", ""), row.get("region", "")
        resource = row.get("resourceId") or row.get("resourceArn")
        kind = row.get("currentResourceType", "Resource")
        change = row.get("actionType", "Review")
        if resource:
            covered.add((account, region, resource))
        advice = "Validate utilization, dependencies and headroom with the owner."
        if "purchase" in change.lower():
            advice = "Rightsize first, then confirm steady demand and existing commitment utilization before buying."
        elif change.lower() in ("delete", "stop"):
            advice = "Confirm ownership, recovery requirements and dependencies before stopping or removing anything."
        evidence = [f"{change}: {row.get('currentResourceSummary') or kind}"]
        if row.get("recommendedResourceSummary"):
            evidence.append(f"Proposed: {row['recommendedResourceSummary']}")
        if row.get("estimatedSavingsPercentage") is not None:
            evidence.append(f"{row['estimatedSavingsPercentage']:.1f}% potential reduction")
        if row.get("restartNeeded"):
            evidence.append("Restart required")
        if row.get("rollbackPossible") is False:
            evidence.append("No rollback")
        if row.get("lastRefreshTimestamp"):
            evidence.append(f"Refreshed {row['lastRefreshTimestamp'].date()}")
        add("Hub", kind, resource or row.get("recommendedResourceType", kind), "; ".join(evidence), advice,
            account=account, region=region, change=change, effort=row.get("implementationEffort", "Unknown"),
            savings=row.get("estimatedMonthlySavings"), currency=row.get("currencyCode"),
            restart=row.get("restartNeeded"), rollback=row.get("rollbackPossible"))

    increases = {}
    for entry in read(raw["drivers"]) or []:
        metric = entry.get("Metrics", {}).get("UnblendedCost", {})
        delta = Decimal(metric.get("Difference", "0"))
        if delta <= 0:
            continue
        keys = dict(dimensions(entry.get("CostSelector", {})))
        usage = keys.get("USAGE_TYPE", "")
        causes = [d.get("Name") or d.get("Type") for d in entry.get("CostDrivers", [])
                  if Decimal(d.get("Metrics", {}).get("UnblendedCost", {}).get("Difference", "0")) > 0]
        cause = ", ".join(filter(None, causes))
        if cause or usage:
            group = increases.setdefault((keys.get("LINKED_ACCOUNT", ""), keys.get("SERVICE") or "Usage"),
                                         {"total": Decimal(0), "unit": metric.get("Unit", ""), "parts": []})
            group["total"] += delta
            group["parts"].append((usage, delta, cause))
    for (account, service), group in sorted(increases.items(), key=lambda item: -item[1]["total"]):
        if group["total"] < 1:
            continue
        parts = "; ".join(f"{usage or 'Usage'} +{delta:,.2f}" + (f" ({cause})" if cause else "")
                          for usage, delta, cause in sorted(group["parts"], key=lambda part: -part[1]))
        add("Drivers", "Cost increase", service, f"+{group['total']:,.2f} {group['unit']} vs prior month: {parts}",
            driver_advice(service, [usage for usage, _, _ in group["parts"]]), account=account)

    for key, result in (read(raw["tags"]) or {}).items():
        allocation = read(result)
        if allocation is None:
            continue
        scope = f"Allocation/{key}"
        scopes.append(scope)
        values = dict(allocation["values"])
        untagged, total = values.get("(untagged)", Decimal(0)), sum(values.values(), Decimal(0))
        if untagged > 0:
            # Round down so a few tagged charges never display as 100% untagged.
            share = (f" ({(untagged / total * 100).quantize(Decimal('0.1'), ROUND_DOWN)}% of charges)"
                     if total > 0 else "")
            add(scope, "Missing allocation", key,
                f"{untagged:,.2f} {allocation['currency']}{share} has no {key} tag value, excluding credits and refunds",
                "Check taggable resources and activation dates. Not all charges support allocation tags.")

    def retention(scope, rows, location):
        small = []
        for name, stored in rows:
            size = stored / (1024 ** 3) if stored is not None else None
            if size is not None and size >= LOG_DETAIL_GIB:
                add(scope, "Log retention", name, f"No explicit expiration; {size:,.2f} GiB stored",
                    "Agree a retention period with audit and security owners. Storage does not measure ingestion.",
                    size=size, **location)
            else:
                small.append((name, size or 0))
        if small:
            total = sum(size for _, size in small)
            examples = ", ".join(name for name, _ in sorted(small, key=lambda item: -item[1])[:3])
            add(scope, "Log retention", f"Log groups under {LOG_DETAIL_GIB} GiB",
                f"{len(small)} without explicit expiration; {total:,.2f} GiB stored in total; e.g. {examples}",
                "Hygiene rather than a saving today. Apply a default retention policy or automation so these "
                "groups do not grow indefinitely.", size=total, **location)

    accounts = read(raw["organizations"])
    active = [a for a in accounts or [] if a.get("State", a.get("Status")) == "ACTIVE"]
    complete = 0
    for result in raw["inventory"]:
        item = read(result)
        if not item:
            continue
        account, region = item["account"], item["region"]
        location = dict(account=account, region=region)
        checks = ("volumes", "addresses", "no_retention", "snapshots")
        complete += all(not item[key]["error"] for key in checks)
        for check in checks:
            rows = read(item[check])
            if rows is None:
                continue
            scope = f"{check}/{account}/{region}"
            scopes.append(scope)
            if check == "no_retention":
                retention(scope, rows, location)
                continue
            for row in rows:
                if check == "volumes":
                    resource, size = row
                    if (account, region, resource) not in covered:
                        add(scope, "Unattached EBS", resource, f"{size} GiB currently available",
                            "Confirm detach time, ownership and recovery needs before removal.", size=size, **location)
                elif check == "addresses":
                    if (account, region, row) not in covered:
                        add(scope, "Unassociated Elastic IP", row, "No association or network interface",
                            "Check DNS, allowlists and planned use before releasing the allocation.", **location)
                else:
                    resource, created = row
                    if (today - dt.date.fromisoformat(created)).days >= 90:
                        add(scope, "Older snapshot", resource, f"Created {created}",
                            "Check AMI dependencies, backup policies and recovery needs. Age alone is not waste.", **location)

    realized = {}
    for label, result in raw["commitments"].items():
        data = read(result)
        if not data or "utilization" not in label:
            continue
        ri = label == "RI utilization"
        value = data.get("RealizedSavings" if ri else "NetSavings")
        if value is not None:
            realized["RI realized savings" if ri else "Savings Plans net savings"] = value
        unused_key = "UnusedHours" if ri else "UnusedCommitment"
        if unused_key not in data:
            continue
        scope = f"Commitments/{label}"
        scopes.append(scope)
        unused = Decimal(data[unused_key])
        if unused > 0:
            add(scope, "Unused commitment", label, f"{unused:,.2f} unused {'hours' if ri else 'USD'}",
                "Review sharing, matching workloads and upcoming expirations before adding commitments.")

    # Keep high-value actions visible even when a single account owns many snapshots.
    findings.sort(key=lambda f: (f["scope"] != "Hub", -(f.get("savings") or 0), -(f.get("size") or 0)))
    return {
        "month": raw["start"].strftime("%Y-%m"), "as_of": today.isoformat(),
        "findings": findings, "scopes": scopes, "gaps": gaps,
        "hub_listed": hub.get("listed", False), "savings": hub.get("deduplicated_savings"), "currency": hub.get("currency"),
        "realized": realized, "commitments": raw["commitments"], "accounts": {a["Id"]: a["Name"] for a in active},
        "coverage": (f"{complete}/{len(active) * len(raw['regions'])} account/Region scans complete"
                     if accounts is not None else "Account coverage unavailable"),
    }
