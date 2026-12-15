"""E1 and P04 alert assertions. Only the isolated Core runner supplies transports."""
import json
import re
import secrets

PROJECT = "lf015_p04_qa_01"
WEBHOOK = "http://n8n:5678/webhook/leadflow"
CRM = "http://crm-mock:8080"
ENRICH = "http://enrichment-mock:8080"
SLACK = "http://slack-mock:8080"


class AlertFailure(RuntimeError):
    pass


def check(name, value):
    if not value:
        raise AlertFailure(name)


def run_alerts(project, http, psql, key, *, include_other_e1=False):
    check("target", project == PROJECT and key.startswith("synthetic-"))
    prefix = "alert_" + secrets.token_hex(8)

    def cfg(base, mode, operation):
        status, result = http(base + "/control/failure", {"mode": mode, "operation": operation})
        check("fixture", status == 200 and result.get("ok") is True)

    def stats(base):
        status, result = http(base + "/stats")
        check("stats", status == 200)
        return result

    def send(label, expected_status, expected_state):
        lead = {"email": f"{prefix}-{label}@example.com", "first_name": "Private", "phone": "+56911111111"}
        status, body = http(WEBHOOK, {"event_id": f"{prefix}_{label}", "source": "website", "lead": lead})
        check("response", status == expected_status and body.get("status") == expected_state)
        check("execution_id", re.fullmatch(r"lf_exec_[0-9a-f]{32}", body.get("execution_id", "")))
        return body["execution_id"]

    def persisted(eid, error):
        # One terminal execution and exactly one matching alert outcome.
        sql = ("SELECT e.status,e.error_type,e.error_code,count(a.execution_id),"
               "max(CASE WHEN a.error_message='Failure alert delivered' AND a.error_code IS NULL "
               "AND a.error_type IS NULL THEN 'delivered' ELSE a.error_code END) FROM leadflow.executions e "
               "LEFT JOIN leadflow.execution_events a ON a.execution_id=e.execution_id AND a.stage='alert' "
               f"WHERE e.execution_id='{eid}' GROUP BY e.status,e.error_type,e.error_code")
        check("ALERT-PERSIST", psql(sql) == f"failed|validation_error|http_400|1|{error}")

    check("fresh database", psql("SELECT count(*) FROM leadflow.executions") == "0")
    check("fresh slack", stats(SLACK)["alert_count"] == 0)
    cfg(CRM, "http_400", "lookup")
    original = send("crm", 502, "failed")
    persisted(original, "delivered")
    before = [stats(base) for base in (CRM, ENRICH, SLACK)]
    slack = before[-1]
    check("ALERT-CRM", slack["calls"]["alert"] == slack["alert_count"] == 1 and
          slack["last_alert"] == {"execution_id": original, "stage": "crm_lookup", "error_code": "http_400"})
    check("ALERT-PRIVACY", all(v not in json.dumps(slack) for v in (prefix, "Private", "+56911111111", key)))

    # Disarm the fixture: an erroneous replay must be visible in normal CRM counters.
    check("disarm", http(CRM + "/control/failure", method="DELETE")[0] == 200)
    duplicate = send("crm", 200, "duplicate")
    check("duplicate owner", duplicate != original and psql(
        f"SELECT duplicate_of FROM leadflow.executions WHERE execution_id='{duplicate}' AND status='duplicate'"
    ) == original)
    check("duplicate alert", psql(
        f"SELECT count(*) FROM leadflow.execution_events WHERE execution_id='{duplicate}' AND stage='alert'"
    ) == "0")
    check("ALERT-NONE-DUPLICATE", before == [stats(base) for base in (CRM, ENRICH, SLACK)])
    persisted(original, "delivered")

    if include_other_e1:
        cfg(ENRICH, "http_400", "enrich")
        eid = send("enrichment", 502, "failed")
        enriched = stats(SLACK)
        check("ALERT-ENRICHMENT", enriched["alert_count"] == 2 and enriched["last_alert"] ==
              {"execution_id": eid, "stage": "enrichment", "error_code": "http_400"})
        check("disarm", http(ENRICH + "/control/failure", method="DELETE")[0] == 200)
        send("success", 200, "success")
        check("ALERT-NONE-SUCCESS", stats(SLACK) == enriched)
        send("success", 200, "duplicate")
        check("ALERT-NONE-DUPLICATE", stats(SLACK) == enriched)

    # One configured adapter attempt. Keep the successful alert as a baseline.
    previous = stats(SLACK)
    cfg(CRM, "http_400", "lookup")
    cfg(SLACK, "http_500", "alert")
    failed = send("slack_failure", 502, "failed")
    persisted(failed, "slack_delivery_failed")
    final = stats(SLACK)
    check("ALERT-NO-RECURSION", final["calls"]["alert"] == previous["calls"]["alert"] + 1 and
          final["alert_count"] == previous["alert_count"] and final["last_alert"] == previous["last_alert"])


if __name__ == "__main__":
    raise SystemExit("Explicit isolated project required. Use run_lf015_core_qa.py --p04-alerts lf015_p04_qa_01")
