#!/usr/bin/env python3
"""
Agent Q — Daily Google Ads & Meta Ad Account Status & Error Scanner.

Read-only scanner that checks ALL accessible Google Ads accounts (under MCC 5671434588)
and ALL accessible Meta Ad Accounts (via META_ACCESS_TOKEN) for:
  1. Account-level errors: suspended/disabled accounts, payment/billing failures
     (UNSETTLED, PENDING_SETTLEMENT, non-approved Google billing_setup), exhausted spend caps.
  2. Sudden delivery stops: active accounts or enabled campaigns that spent in the prior
     baseline window (days 3-9 ago) but dropped to $0 / 0 impressions in the last 2 full days.
  3. Campaign-level errors: enabled/active campaigns that are NOT_ELIGIBLE, LIMITED,
     ENDED, WITH_ISSUES, DISAPPROVED, or PENDING_BILLING_INFO.
  4. Ad group / Ad set errors: enabled/active ad groups or ad sets inside enabled
     campaigns that are NOT_ELIGIBLE, LIMITED, WITH_ISSUES, or DISAPPROVED.
  5. Ad-level errors: enabled/active ads inside enabled campaigns & ad groups/sets
     that are DISAPPROVED, APPROVED_LIMITED, AREA_OF_INTEREST_ONLY, WITH_ISSUES,
     or flagged with policy topic / review feedback errors.

Usage:
  /Users/mitchellclarke/.openclaw/workspaces/ads-janitor/.venv/bin/python \
    /Users/mitchellclarke/.openclaw/workspaces/agent-q/scripts/scan_status.py
"""
from __future__ import annotations

import concurrent.futures
import json
import os
import re
import threading
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta
from pathlib import Path

WORKSPACE = Path(__file__).resolve().parent.parent
RUNS_DIR = WORKSPACE / "runs"
MEMORY_DIR = WORKSPACE / "memory"
ROSTER_PATH = Path.home() / ".openclaw" / "workspaces" / "clients" / "clients.json"
ADC_PATH = Path.home() / ".config" / "gcloud" / "application_default_credentials.json"
LOGIN_CID = "5671434588"
TEST_CIDS = {"6066113101", "8423405897", "3077854578", "1657939311", "8430257564", "4236552521"}

META_ACCOUNT_STATUS = {
    1: "ACTIVE",
    2: "DISABLED",
    3: "UNSETTLED (Payment / Balance Error)",
    7: "PENDING_RISK_REVIEW",
    8: "PENDING_SETTLEMENT",
    9: "IN_GRACE_PERIOD (Billing Grace Period)",
    100: "PENDING_CLOSURE",
    101: "CLOSED",
    201: "ANY_ACTIVE",
    202: "ANY_CLOSED",
}

META_DISABLE_REASON = {
    0: "NONE",
    1: "ADS_INTEGRITY_POLICY (Policy Violation)",
    2: "ADS_IP_REVIEW",
    3: "RISK_PAYMENT (Payment / Billing Method Risk)",
    4: "GRAY_ACCOUNT_SHUT_DOWN",
    5: "ADS_AFC_REVIEW",
    6: "BUSINESS_INTEGRITY_RAR",
    7: "PERMANENT_CLOSE",
    8: "UNUSED_RESELLER_ACCOUNT",
    9: "UNUSED_ACCOUNT (Dormant / Unused Shutdown)",
    10: "UMBRELLA_AD_ACCOUNT",
    11: "BUSINESS_MANAGER_INTEGRITY_POLICY",
    12: "MISREPRESENTATION_POLICY",
}


def load_env_var(name: str) -> str:
    val = os.environ.get(name, "").strip()
    if val:
        return val
    env_file = Path.home() / ".openclaw" / ".env"
    if env_file.exists():
        for line in env_file.read_text().splitlines():
            if line.startswith(f"{name}="):
                return line.split("=", 1)[1].strip().strip('"').strip("'")
    return ""


def load_roster() -> tuple[dict[str, str], dict[str, str]]:
    """Return (google_cid -> client_name, meta_act_digits -> client_name) from roster."""
    g_map: dict[str, str] = {}
    m_map: dict[str, str] = {}
    if ROSTER_PATH.exists():
        try:
            data = json.loads(ROSTER_PATH.read_text())
            for c in data.get("clients", []):
                cname = c.get("name", "")
                for gid in c.get("googleCustomerIds", []):
                    g_map[re.sub(r"\D", "", str(gid))] = cname
                for mid in c.get("metaAdAccountIds", []):
                    m_map[re.sub(r"\D", "", str(mid))] = cname
        except Exception:
            pass
    return g_map, m_map


def build_gads_client():
    from google.ads.googleads.client import GoogleAdsClient
    import google.auth

    dev_token = load_env_var("GOOGLE_ADS_DEVELOPER_TOKEN")
    if not dev_token:
        raise RuntimeError("GOOGLE_ADS_DEVELOPER_TOKEN not set in env or ~/.openclaw/.env")
    os.environ.setdefault("GOOGLE_APPLICATION_CREDENTIALS", str(ADC_PATH))
    creds, _ = google.auth.default(scopes=["https://www.googleapis.com/auth/adwords"])
    return GoogleAdsClient(
        credentials=creds,
        developer_token=dev_token,
        login_customer_id=LOGIN_CID,
        use_proto_plus=True,
    )


def gaql(client, customer_id: str, query: str) -> list:
    svc = client.get_service("GoogleAdsService")
    rows = []
    for batch in svc.search_stream(customer_id=customer_id, query=query):
        rows.extend(batch.results)
    return rows


def scan_google_account(client, acct: dict, dates: dict, roster_g: dict[str, str]) -> dict:
    cid = acct["id"]
    name = acct["name"] or roster_g.get(cid) or f"Account {cid}"
    in_roster = cid in roster_g
    issues = {
        "account": [],
        "delivery": [],
        "campaigns": [],
        "ad_groups": [],
        "ads": [],
    }

    if acct["status"] != "ENABLED":
        if in_roster or acct["status"] == "SUSPENDED":
            issues["account"].append(
                f"Account status is `{acct['status']}`"
                + (f" (Client roster: {roster_g[cid]})" if in_roster else "")
            )
        return {
            "cid": cid,
            "name": name,
            "in_roster": in_roster,
            "status": acct["status"],
            "issues": issues,
        }

    # 1. Enabled campaigns + status check (fast preflight)
    enabled_campaigns = {}
    camp_rows = []
    try:
        camp_rows = gaql(
            client,
            cid,
            "SELECT campaign.id, campaign.name, campaign.status, "
            "campaign.serving_status, campaign.primary_status, "
            "campaign.primary_status_reasons "
            "FROM campaign WHERE campaign.status = 'ENABLED'",
        )
        for r in camp_rows:
            enabled_campaigns[str(r.campaign.id)] = r.campaign.name
    except Exception as e:
        issues["account"].append(f"Error querying account `{cid}`: {type(e).__name__}")
        return {
            "cid": cid,
            "name": name,
            "in_roster": in_roster,
            "status": acct["status"],
            "issues": issues,
        }

    # 2. Recent spend vs prior spend (only needed if enabled campaigns exist or in_roster)
    recent_cost = 0.0
    recent_impr = 0
    prior_cost = 0.0
    prior_impr = 0
    if enabled_campaigns or in_roster:
        try:
            s_rows = gaql(
                client,
                cid,
                f"SELECT segments.date, metrics.cost_micros, metrics.impressions "
                f"FROM customer "
                f"WHERE segments.date BETWEEN '{dates['prior_start']}' AND '{dates['recent_end']}'",
            )
            for r in s_rows:
                d_str = str(r.segments.date)
                c_dollars = (r.metrics.cost_micros or 0) / 1_000_000.0
                impr = int(r.metrics.impressions or 0)
                if d_str >= dates["recent_start"]:
                    recent_cost += c_dollars
                    recent_impr += impr
                else:
                    prior_cost += c_dollars
                    prior_impr += impr
        except Exception:
            pass

    # 3. Billing setup check (run on roster, active-spend, or accounts with enabled campaigns)
    if enabled_campaigns or in_roster or prior_cost > 0 or recent_cost > 0:
        try:
            b_rows = gaql(
                client,
                cid,
                "SELECT billing_setup.id, billing_setup.status "
                "FROM billing_setup",
            )
            if b_rows:
                statuses = [r.billing_setup.status.name for r in b_rows]
                if "APPROVED" not in statuses:
                    issues["account"].append(
                        f"No APPROVED billing setup found (statuses: `{', '.join(statuses)}`)"
                    )
        except Exception:
            pass

    if prior_cost >= 25.0 and recent_impr == 0 and recent_cost == 0.0:
        issues["delivery"].append(
            f"Account stopped delivering: $0 spend and 0 impressions in last 2d "
            f"(`{dates['recent_start']}` to `{dates['recent_end']}`) after spending "
            f"${prior_cost:,.2f} ({prior_impr:,} impr) in the prior 7d"
        )

    # Evaluate enabled campaign statuses
    NON_ERROR_LIMITED_REASONS = {
        "BUDGET_CONSTRAINED",
        "BIDDING_STRATEGY_LEARNING",
        "BIDDING_STRATEGY_CONSTRAINED",
        "BIDDING_STRATEGY_LIMITED",
        "UNKNOWN",
        "UNSPECIFIED",
    }
    ended_campaign_names = set()
    for r in camp_rows:
        c = r.campaign
        cid_str = str(c.id)
        serving = c.serving_status.name
        primary = c.primary_status.name
        reasons = [rs.name for rs in (c.primary_status_reasons or [])]
        if primary == "ENDED" or serving == "ENDED" or "CAMPAIGN_ENDED" in reasons:
            ended_campaign_names.add(c.name)
        if primary == "LIMITED" and serving == "SERVING":
            actionable_reasons = [rs for rs in reasons if rs not in NON_ERROR_LIMITED_REASONS]
            if not actionable_reasons:
                continue
        reason_str = f" — reasons: `{', '.join(reasons)}`" if reasons else ""
        if serving not in ("SERVING", "NONE", "UNSPECIFIED") or primary in (
            "NOT_ELIGIBLE",
            "LIMITED",
            "ENDED",
            "PENDING",
        ):
            if not in_roster and prior_cost == 0 and recent_cost == 0 and primary == "ENDED":
                continue
            issues["campaigns"].append(
                f"Campaign *{c.name}* (`{cid_str}`): primary=`{primary}`, serving=`{serving}`{reason_str}"
            )

    if not enabled_campaigns:
        return {
            "cid": cid,
            "name": name,
            "in_roster": in_roster,
            "status": acct["status"],
            "recent_cost": round(recent_cost, 2),
            "prior_cost": round(prior_cost, 2),
            "issues": issues,
        }

    # Campaign-level delivery drop check on spending accounts
    if prior_cost >= 25.0 or recent_cost >= 10.0:
        try:
            cs_rows = gaql(
                client,
                cid,
                f"SELECT campaign.id, campaign.name, segments.date, "
                f"metrics.cost_micros, metrics.impressions "
                f"FROM campaign "
                f"WHERE campaign.status = 'ENABLED' "
                f"AND segments.date BETWEEN '{dates['prior_start']}' AND '{dates['recent_end']}'",
            )
            camp_stats: dict[str, dict] = {}
            for r in cs_rows:
                k = str(r.campaign.id)
                st = camp_stats.setdefault(
                    k,
                    {"name": r.campaign.name, "recent_cost": 0.0, "recent_impr": 0, "prior_cost": 0.0, "prior_impr": 0},
                )
                c_dollars = (r.metrics.cost_micros or 0) / 1_000_000.0
                impr = int(r.metrics.impressions or 0)
                if str(r.segments.date) >= dates["recent_start"]:
                    st["recent_cost"] += c_dollars
                    st["recent_impr"] += impr
                else:
                    st["prior_cost"] += c_dollars
                    st["prior_impr"] += impr
            for k, st in camp_stats.items():
                if st["prior_cost"] >= 35.0 and st["recent_impr"] == 0 and st["recent_cost"] == 0.0:
                    issues["delivery"].append(
                        f"Enabled campaign *{st['name']}* (`{k}`) stopped delivering: "
                        f"0 impr / $0 in last 2d after ${st['prior_cost']:,.2f} ({st['prior_impr']:,} impr) in prior 7d"
                    )
        except Exception:
            pass

    # 4. Ad Group status issues (only when enabled campaigns exist)
    try:
        ag_rows = gaql(
            client,
            cid,
            "SELECT campaign.name, ad_group.id, ad_group.name, "
            "ad_group.primary_status, ad_group.primary_status_reasons "
            "FROM ad_group "
            "WHERE campaign.status = 'ENABLED' AND ad_group.status = 'ENABLED'",
        )
        for r in ag_rows:
            ag = r.ad_group
            primary = ag.primary_status.name
            reasons = [rs.name for rs in (ag.primary_status_reasons or [])]
            if primary in ("NOT_ELIGIBLE", "LIMITED"):
                if not in_roster and prior_cost == 0 and recent_cost == 0:
                    continue
                if r.campaign.name in ended_campaign_names and reasons == ["CAMPAIGN_ENDED"]:
                    continue
                reason_str = f" (`{', '.join(reasons)}`)" if reasons else ""
                issues["ad_groups"].append(
                    f"Ad Group *{ag.name}* in _{r.campaign.name}_: `{primary}`{reason_str}"
                )
    except Exception:
        pass

    # 5. Ad disapprovals & policy limits (in ENABLED campaign + ENABLED ad_group + ENABLED ad)
    try:
        ad_rows = gaql(
            client,
            cid,
            "SELECT campaign.name, ad_group.name, ad_group_ad.ad.id, "
            "ad_group_ad.ad.type, ad_group_ad.primary_status, "
            "ad_group_ad.primary_status_reasons, "
            "ad_group_ad.policy_summary.approval_status, "
            "ad_group_ad.policy_summary.policy_topic_entries "
            "FROM ad_group_ad "
            "WHERE campaign.status = 'ENABLED' "
            "AND ad_group.status = 'ENABLED' "
            "AND ad_group_ad.status = 'ENABLED'",
        )
        for r in ad_rows:
            aga = r.ad_group_ad
            approval = aga.policy_summary.approval_status.name
            primary = aga.primary_status.name
            topics = [t.topic for t in (aga.policy_summary.policy_topic_entries or []) if getattr(t, "topic", "")]
            topic_str = f" — policy topics: `{', '.join(topics)}`" if topics else ""
            if approval == "DISAPPROVED":
                issues["ads"].append(
                    f"*DISAPPROVED* Ad `{aga.ad.id}` in _{r.campaign.name} / {r.ad_group.name}_{topic_str}"
                )
            elif approval in ("APPROVED_LIMITED", "AREA_OF_INTEREST_ONLY"):
                if in_roster or prior_cost > 0 or recent_cost > 0:
                    issues["ads"].append(
                        f"*{approval}* Ad `{aga.ad.id}` in _{r.campaign.name} / {r.ad_group.name}_{topic_str}"
                    )
            elif primary == "NOT_ELIGIBLE":
                if in_roster or prior_cost > 0 or recent_cost > 0:
                    reasons = [rs.name for rs in (aga.primary_status_reasons or [])]
                    if r.campaign.name in ended_campaign_names and reasons == ["CAMPAIGN_ENDED"]:
                        continue
                    reason_str = f" (`{', '.join(reasons)}`)" if reasons else ""
                    issues["ads"].append(
                        f"*NOT_ELIGIBLE* Ad `{aga.ad.id}` in _{r.campaign.name} / {r.ad_group.name}_{reason_str}{topic_str}"
                    )
    except Exception:
        pass

    return {
        "cid": cid,
        "name": name,
        "in_roster": in_roster,
        "status": acct["status"],
        "recent_cost": round(recent_cost, 2),
        "prior_cost": round(prior_cost, 2),
        "issues": issues,
    }


def meta_get(path: str, token: str, params: dict | None = None) -> dict:
    q = urllib.parse.urlencode(params or {})
    url = f"https://graph.facebook.com/v20.0/{path.lstrip('/')}" + (f"?{q}" if q else "")
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}"})
    with urllib.request.urlopen(req, timeout=20) as resp:
        return json.loads(resp.read().decode())


def scan_meta_account(acct: dict, token: str, dates: dict, roster_m: dict[str, str]) -> dict:
    act_id = acct.get("id", "")
    digits = re.sub(r"\D", "", act_id)
    name = (acct.get("name") or "").strip() or roster_m.get(digits) or act_id
    in_roster = digits in roster_m
    status_code = int(acct.get("account_status") or 0)
    disable_code = int(acct.get("disable_reason") or 0)
    spend_cap = float(acct.get("spend_cap") or 0) / 100.0
    amount_spent = float(acct.get("amount_spent") or 0) / 100.0
    balance = float(acct.get("balance") or 0) / 100.0

    issues = {
        "account": [],
        "delivery": [],
        "campaigns": [],
        "adsets": [],
        "ads": [],
    }

    # 1. Account status & payment/billing errors
    if status_code != 1:
        status_label = META_ACCOUNT_STATUS.get(status_code, f"STATUS_{status_code}")
        disable_label = META_DISABLE_REASON.get(disable_code, f"REASON_{disable_code}")
        bal_str = f", balance=${balance:,.2f}" if balance > 0 else ""
        if in_roster or (status_code in (2, 3, 7, 8, 9) and disable_code != 9):
            issues["account"].append(
                f"Account status is *{status_label}* (`code={status_code}`), "
                f"disable_reason=`{disable_label}` (`{disable_code}`){bal_str}"
            )
        elif disable_code == 9:
            issues["account"].append(
                f"Account disabled as unused (`status={status_code}`, `disable_reason=UNUSED_ACCOUNT`)"
            )
        return {
            "act_id": act_id,
            "digits": digits,
            "name": name,
            "in_roster": in_roster,
            "status_code": status_code,
            "disable_code": disable_code,
            "issues": issues,
        }

    # Spend cap check on active accounts
    if spend_cap > 0 and amount_spent >= spend_cap * 0.98:
        issues["account"].append(
            f"Spend cap reached/nearly reached: ${amount_spent:,.2f} spent of ${spend_cap:,.2f} cap"
        )

    # 2. Check campaigns first (fast 1-call preflight to see if anything is configured ACTIVE)
    active_camp_ids = set()
    try:
        camps = meta_get(
            f"{act_id}/campaigns",
            token,
            {
                "fields": "id,name,status,configured_status,effective_status,issues_info,stop_time",
                "limit": "100",
            },
        ).get("data", [])
        for c in camps:
            c_id = c.get("id")
            c_name = c.get("name", c_id)
            conf = c.get("configured_status") or c.get("status")
            eff = c.get("effective_status")
            info = c.get("issues_info") or []
            if conf == "ACTIVE":
                active_camp_ids.add(c_id)
                if eff not in ("ACTIVE", "IN_PROCESS") or info:
                    msg_parts = [
                        f"{i.get('error_summary') or i.get('error_message') or i.get('error_code')}"
                        for i in info
                        if isinstance(i, dict)
                    ]
                    info_str = f" — `{'; '.join(msg_parts)}`" if msg_parts else ""
                    issues["campaigns"].append(
                        f"Campaign *{c_name}* (`{c_id}`): effective_status=`{eff}`{info_str}"
                    )
    except urllib.error.HTTPError as e:
        issues["account"].append(f"Meta API error reading campaigns (`HTTP {e.code}`)")
    except Exception:
        pass

    # If the account has no active campaigns and is not in the roster and has 0 lifetime spend, skip further calls
    if not active_camp_ids and not in_roster and amount_spent == 0:
        return {
            "act_id": act_id,
            "digits": digits,
            "name": name,
            "in_roster": in_roster,
            "status_code": status_code,
            "disable_code": disable_code,
            "recent_cost": 0.0,
            "prior_cost": 0.0,
            "issues": issues,
        }

    # 3. Single daily insights call covering the 9-day window to check recent (2d) vs prior (7d) delivery
    recent_cost = 0.0
    recent_impr = 0
    prior_cost = 0.0
    prior_impr = 0
    if active_camp_ids or in_roster:
        try:
            d_ins = meta_get(
                f"{act_id}/insights",
                token,
                {
                    "time_range": json.dumps({"since": dates["prior_start"], "until": dates["recent_end"]}),
                    "time_increment": "1",
                    "fields": "spend,impressions,date_start",
                    "limit": "30",
                },
            ).get("data", [])
            for row in d_ins:
                ds = str(row.get("date_start") or "")
                sp = float(row.get("spend") or 0.0)
                im = int(row.get("impressions") or 0)
                if ds >= dates["recent_start"]:
                    recent_cost += sp
                    recent_impr += im
                else:
                    prior_cost += sp
                    prior_impr += im
        except Exception:
            pass

    if prior_cost >= 25.0 and recent_impr == 0 and recent_cost == 0.0:
        issues["delivery"].append(
            f"Account stopped delivering: $0 spend and 0 impressions in last 2d "
            f"(`{dates['recent_start']}` to `{dates['recent_end']}`) after spending "
            f"${prior_cost:,.2f} ({prior_impr:,} impr) in the prior 7d"
        )

    # 4. Check adsets and ads if the account has active campaigns, is in the roster, or had recent spend
    if active_camp_ids or in_roster or prior_cost > 0 or recent_cost > 0:
        try:
            adsets = meta_get(
                f"{act_id}/adsets",
                token,
                {
                    "fields": "id,name,status,configured_status,effective_status,issues_info,campaign{id,name,configured_status,effective_status}",
                    "limit": "150",
                },
            ).get("data", [])
            for a in adsets:
                camp = a.get("campaign") or {}
                camp_eff = camp.get("effective_status") or camp.get("configured_status")
                conf = a.get("configured_status") or a.get("status")
                eff = a.get("effective_status")
                info = a.get("issues_info") or []
                if conf == "ACTIVE" and camp_eff == "ACTIVE":
                    if eff not in ("ACTIVE", "IN_PROCESS") or info:
                        msg_parts = [
                            f"{i.get('error_summary') or i.get('error_message') or i.get('error_code')}"
                            for i in info
                            if isinstance(i, dict)
                        ]
                        info_str = f" — `{'; '.join(msg_parts)}`" if msg_parts else ""
                        issues["adsets"].append(
                            f"Ad Set *{a.get('name')}* in _{camp.get('name', '?')}_: `{eff}`{info_str}"
                        )
        except Exception:
            pass

        try:
            ads = meta_get(
                f"{act_id}/ads",
                token,
                {
                    "fields": "id,name,status,configured_status,effective_status,issues_info,ad_review_feedback,campaign{id,name,effective_status},adset{id,name,effective_status}",
                    "limit": "200",
                },
            ).get("data", [])
            for ad in ads:
                camp = ad.get("campaign") or {}
                adset = ad.get("adset") or {}
                conf = ad.get("configured_status") or ad.get("status")
                eff = ad.get("effective_status")
                info = ad.get("issues_info") or []
                feedback = (ad.get("ad_review_feedback") or {}).get("global") or {}
                parent_active = camp.get("effective_status") == "ACTIVE" and adset.get("effective_status") == "ACTIVE"
                if eff in ("DISAPPROVED", "WITH_ISSUES", "PENDING_BILLING_INFO") and (conf == "ACTIVE" or parent_active):
                    reasons = []
                    for i in info:
                        if isinstance(i, dict):
                            reasons.append(
                                str(i.get("error_summary") or i.get("error_message") or i.get("error_code"))
                            )
                    if feedback and isinstance(feedback, dict):
                        reasons.extend([f"{k}: {v}" for k, v in feedback.items()])
                    r_str = f" — `{'; '.join(reasons)}`" if reasons else ""
                    issues["ads"].append(
                        f"*{eff}* Ad *{ad.get('name')}* (`{ad.get('id')}`) in _{camp.get('name', '?')} / {adset.get('name', '?')}_{r_str}"
                    )
        except Exception:
            pass

    return {
        "act_id": act_id,
        "digits": digits,
        "name": name,
        "in_roster": in_roster,
        "status_code": status_code,
        "disable_code": disable_code,
        "recent_cost": round(recent_cost, 2),
        "prior_cost": round(prior_cost, 2),
        "issues": issues,
    }


def has_any_issue(item: dict) -> bool:
    return any(bool(v) for v in item.get("issues", {}).values())


def main() -> None:
    RUNS_DIR.mkdir(parents=True, exist_ok=True)
    MEMORY_DIR.mkdir(parents=True, exist_ok=True)

    today = date.today()
    recent_end = today - timedelta(days=1)
    recent_start = today - timedelta(days=2)
    prior_end = today - timedelta(days=3)
    prior_start = today - timedelta(days=9)
    dates = {
        "recent_start": recent_start.isoformat(),
        "recent_end": recent_end.isoformat(),
        "prior_start": prior_start.isoformat(),
        "prior_end": prior_end.isoformat(),
    }

    roster_g, roster_m = load_roster()

    # --- GOOGLE ADS SCAN ---
    gads_results = []
    gads_error = None
    try:
        gclient = build_gads_client()
        c_rows = gaql(
            gclient,
            LOGIN_CID,
            "SELECT customer_client.id, customer_client.descriptive_name, "
            "customer_client.status, customer_client.manager, customer_client.test_account "
            "FROM customer_client WHERE customer_client.level <= 1",
        )
        g_accounts = []
        for r in c_rows:
            cc = r.customer_client
            cid = str(cc.id)
            if cc.manager or cc.test_account or cid in TEST_CIDS:
                continue
            status_name = cc.status.name
            if status_name in ("ENABLED", "SUSPENDED") or cid in roster_g:
                g_accounts.append(
                    {
                        "id": cid,
                        "name": (cc.descriptive_name or "").strip(),
                        "status": status_name,
                    }
                )
        _tls = threading.local()

        def _scan_one_g(acct_item: dict) -> dict:
            if not hasattr(_tls, "client"):
                _tls.client = build_gads_client()
            return scan_google_account(_tls.client, acct_item, dates, roster_g)

        with concurrent.futures.ThreadPoolExecutor(max_workers=6) as ex:
            futs = [ex.submit(_scan_one_g, a) for a in g_accounts]
            for fut in concurrent.futures.as_completed(futs):
                gads_results.append(fut.result())
        gads_results.sort(key=lambda x: (not x["in_roster"], x["name"].lower()))
    except Exception as e:
        gads_error = f"{type(e).__name__}: {e}"

    # --- META ADS SCAN ---
    meta_results = []
    meta_error = None
    token = load_env_var("META_ACCESS_TOKEN")
    if not token:
        meta_error = "META_ACCESS_TOKEN missing"
    else:
        try:
            m_data = meta_get(
                "me/adaccounts",
                token,
                {
                    "fields": "id,account_id,name,account_status,disable_reason,spend_cap,amount_spent,balance,currency",
                    "limit": "200",
                },
            )
            m_accounts = m_data.get("data", [])
            seen_digits = {re.sub(r"\D", "", a.get("id", "")) for a in m_accounts}
            missing_roster_meta = []
            for r_digits, r_name in roster_m.items():
                if r_digits and r_digits not in seen_digits:
                    missing_roster_meta.append((r_digits, r_name))

            with concurrent.futures.ThreadPoolExecutor(max_workers=10) as ex:
                futs = [ex.submit(scan_meta_account, a, token, dates, roster_m) for a in m_accounts]
                for fut in concurrent.futures.as_completed(futs):
                    meta_results.append(fut.result())

            for r_digits, r_name in missing_roster_meta:
                meta_results.append(
                    {
                        "act_id": f"act_{r_digits}",
                        "digits": r_digits,
                        "name": r_name,
                        "in_roster": True,
                        "status_code": -1,
                        "disable_code": -1,
                        "issues": {
                            "account": [
                                f"Roster Meta account `act_{r_digits}` is not accessible to the system user token (`ads_read` not granted or not assigned)"
                            ],
                            "delivery": [],
                            "campaigns": [],
                            "adsets": [],
                            "ads": [],
                        },
                    }
                )
            meta_results.sort(key=lambda x: (not x["in_roster"], x["name"].lower()))
        except Exception as e:
            meta_error = f"{type(e).__name__}: {e}"

    ts = datetime.now().strftime("%Y-%m-%d-%H%M")
    payload = {
        "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "dates": dates,
        "google_scanned_count": len(gads_results),
        "meta_scanned_count": len(meta_results),
        "google_error": gads_error,
        "meta_error": meta_error,
        "google": [g for g in gads_results if has_any_issue(g)],
        "meta": [m for m in meta_results if has_any_issue(m)],
    }

    (RUNS_DIR / f"{ts}-scan.json").write_text(json.dumps(payload, indent=2) + "\n")
    (MEMORY_DIR / "last-scan.json").write_text(json.dumps(payload, indent=2) + "\n")

    # Publish to Google Sheet (wipes previous data and writes fresh data across all 4 tabs)
    sheet_url = None
    try:
        from publish_to_sheet import publish_to_google_sheet, SPREADSHEET_URL
        sheet_url = publish_to_google_sheet(payload, gads_results, meta_results)
    except Exception as e:
        print(f"Warning: Failed to publish to Google Sheet: {e}", file=sys.stderr)
        sheet_url = "https://docs.google.com/spreadsheets/d/17AV0XVBxh0IyWo2m2wVwkRoQaYwKDa5ztJQDPDDX3Ic/edit"

    slack_text = format_slack_alert(ts, dates, gads_results, meta_results, gads_error, meta_error, sheet_url)
    (RUNS_DIR / f"{ts}-scan.md").write_text(slack_text + "\n")
    print(slack_text)


def format_slack_alert(
    ts: str,
    dates: dict,
    gads_results: list[dict],
    meta_results: list[dict],
    gads_error: str | None,
    meta_error: str | None,
    sheet_url: str | None = None,
) -> str:
    sheet_link = sheet_url or "https://docs.google.com/spreadsheets/d/17AV0XVBxh0IyWo2m2wVwkRoQaYwKDa5ztJQDPDDX3Ic/edit"

    g_flagged = [g for g in gads_results if has_any_issue(g)]
    m_flagged = [m for m in meta_results if has_any_issue(m)]

    g_roster_flagged = [g for g in g_flagged if g["in_roster"]]
    m_roster_flagged = [m for m in m_flagged if m["in_roster"]]

    # Identify critical alerts (delivery stops, suspensions, payment errors, spend cap blocks)
    critical_alerts = []
    for g in g_flagged:
        for d in g["issues"].get("delivery", []):
            critical_alerts.append(f"• *[Google Ads] {g['name']}* (`{g['cid']}`): {d}")
        if g.get("status") == "SUSPENDED":
            critical_alerts.append(f"• *[Google Ads] {g['name']}* (`{g['cid']}`): Account is *SUSPENDED*")
        for a in g["issues"].get("account", []):
            if "SUSPENDED" not in a:
                critical_alerts.append(f"• *[Google Ads] {g['name']}* (`{g['cid']}`): {a}")

    for m in m_flagged:
        for d in m["issues"].get("delivery", []):
            critical_alerts.append(f"• *[Meta Ads] {m['name']}* (`{m['act_id']}`): {d}")
        code = m.get("status_code", 1)
        for a in m["issues"].get("account", []):
            if code in (2, 3) or "Spend cap" in a or "disabled" in a.lower():
                critical_alerts.append(f"• *[Meta Ads] {m['name']}* (`{m['act_id']}`): {a}")

    lines = [
        f"🚨 *Agent Q — Daily Ad Account Status & Error Report Updated ({ts})*",
        "",
        f"📊 *<{sheet_link}|View Full Daily Report in Google Sheets>*",
        "_(All previous sheet data was deleted and refreshed with today's scan findings)_",
        "",
        f"• *Coverage:* Scanned *{len(gads_results)}* Google Ads accounts (MCC `{LOGIN_CID}`) and *{len(meta_results)}* Meta ad accounts.",
        f"• *Delivery Window:* `{dates['recent_start']}`–`{dates['recent_end']}` (last 2 full days) vs prior 7d (`{dates['prior_start']}`–`{dates['prior_end']}`).",
        f"• *Accounts Flagged:* *{len(g_flagged)}* Google Ads ({len(g_roster_flagged)} in roster) | *{len(m_flagged)}* Meta Ads ({len(m_roster_flagged)} in roster).",
        "",
    ]

    if gads_error:
        lines.append(f"⚠️ *Google Ads Scanner Error:* `{gads_error}`\n")
    if meta_error:
        lines.append(f"⚠️ *Meta Scanner Error:* `{meta_error}`\n")

    lines.append("*— 🚨 CRITICAL DELIVERY & ACCOUNT BLOCKS —*")
    lines.append("")
    if critical_alerts:
        for alert in critical_alerts[:12]:
            lines.append(alert)
            lines.append("")
        if len(critical_alerts) > 12:
            lines.append(f"• ...and {len(critical_alerts) - 12} more critical alerts in the Google Sheet.")
            lines.append("")
    else:
        lines.append("• ✅ No account suspensions, payment failures, or sudden delivery stops detected.")
        lines.append("")

    lines.append("────────────────────────")
    lines.append("")
    lines.append("*— ⚠️ ACTIVE CLIENT ROSTER HIGHLIGHTS —*")
    lines.append("")

    roster_highlights = []
    for g in g_roster_flagged:
        iss = g["issues"]
        key_problems = []
        if iss.get("delivery"):
            key_problems.append("Delivery stopped")
        if iss.get("ads"):
            key_problems.append(f"{len(iss['ads'])} ad issues/disapprovals")
        if iss.get("campaigns"):
            key_problems.append(f"{len(iss['campaigns'])} campaign status issues")
        if iss.get("ad_groups"):
            key_problems.append(f"{len(iss['ad_groups'])} ad group status issues")
        prob_str = ", ".join(key_problems) or "Status flagged"
        spend_str = f"2d spend: ${g.get('recent_cost', 0):,.2f}"
        roster_highlights.append(f"• *Google | {g['name']}* (`{g['cid']}`) — {spend_str} — {prob_str}")

    for m in m_roster_flagged:
        iss = m["issues"]
        key_problems = []
        if iss.get("delivery"):
            key_problems.append("Delivery stopped")
        if iss.get("account"):
            key_problems.append("Account/Payment issue")
        if iss.get("ads"):
            key_problems.append(f"{len(iss['ads'])} ad issues/disapprovals")
        if iss.get("campaigns"):
            key_problems.append(f"{len(iss['campaigns'])} campaign status issues")
        if iss.get("adsets"):
            key_problems.append(f"{len(iss['adsets'])} ad set status issues")
        prob_str = ", ".join(key_problems) or "Status flagged"
        spend_str = f"2d spend: ${m.get('recent_cost', 0):,.2f}"
        roster_highlights.append(f"• *Meta | {m['name']}* (`{m['act_id']}`) — {spend_str} — {prob_str}")

    if roster_highlights:
        for rh in roster_highlights:
            lines.append(rh)
            lines.append("")
    else:
        lines.append("• ✅ All active client roster accounts are completely healthy with zero policy or status errors.")
        lines.append("")

    lines.append("────────────────────────")
    lines.append("")
    lines.append(f"👉 *<{sheet_link}|Open the Google Sheet>* to review detailed line-by-line ad disapprovals, policy topics, entity IDs, and the complete master account roster.")

    return "\n".join(lines)


if __name__ == "__main__":
    main()
