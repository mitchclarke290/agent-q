#!/usr/bin/env python3
"""
Agent Q — Google Sheets Daily Status & Error Report Publisher.
Spreadsheet ID: 17AV0XVBxh0IyWo2m2wVwkRoQaYwKDa5ztJQDPDDX3Ic

Publishes daily health, status, billing, policy, and delivery error reports to Google Sheets.
Ensures all previous data is wiped and cleanly replaced with fresh data on every update.

Tabs:
  1. 'Executive Summary': High-level KPI cards, critical alerts, and flagged accounts table.
  2. 'Google Ads Issues': Full line-by-line itemized Google Ads policy/status errors.
  3. 'Meta Ads Issues': Full line-by-line itemized Meta Ads policy/status errors.
  4. 'All Accounts Overview': Complete master table of all scanned Google & Meta accounts.
"""
from __future__ import annotations

import concurrent.futures
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

WORKSPACE = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = WORKSPACE / "scripts"
RUNS_DIR = WORKSPACE / "runs"
MEMORY_DIR = WORKSPACE / "memory"

SPREADSHEET_ID = "17AV0XVBxh0IyWo2m2wVwkRoQaYwKDa5ztJQDPDDX3Ic"
SPREADSHEET_URL = f"https://docs.google.com/spreadsheets/d/{SPREADSHEET_ID}/edit"
ACCOUNT = "mitchell@adaptingsocial.com"

# Exact Sheet GIDs on the newly created spreadsheet
GID_EXEC_SUMMARY = 1251391375
GID_GADS_ISSUES = 1056794664
GID_META_ISSUES = 592415970
GID_ALL_ACCOUNTS = 2088477168


def _gog(args: list[str], input_text: str | None = None) -> tuple[int, str, str]:
    proc = subprocess.run(
        ["gog", "--no-input", "-a", ACCOUNT, *args],
        input=input_text,
        capture_output=True,
        text=True,
    )
    return proc.returncode, proc.stdout, proc.stderr


def clear_tab_data() -> None:
    """Clear all cell values across all 4 tabs to ensure previous data is wiped."""
    tabs = ["Executive Summary", "Google Ads Issues", "Meta Ads Issues", "All Accounts Overview"]
    for tab in tabs:
        code, stdout, stderr = _gog(["sheets", "clear", SPREADSHEET_ID, f"'{tab}'!A1:Z5000", "--json"])
        if code != 0:
            print(f"Warning clearing tab '{tab}': {stderr or stdout}", file=sys.stderr)


def parse_google_issue(acct: dict, cat: str, raw_text: str) -> dict:
    text = raw_text.strip()
    status = "FLAGGED"
    level = "Account"
    entity_name = acct.get("name") or acct.get("cid")
    entity_id = acct.get("cid", "")
    details = text

    if cat == "account":
        level = "Account"
        if "SUSPENDED" in text:
            status = "SUSPENDED"
        elif "PENDING" in text:
            status = "PENDING_SETUP"
        details = text.replace("*", "")
    elif cat == "delivery":
        level = "Delivery"
        status = "STOPPED_DELIVERING"
        m = re.search(r"campaign \*(.*?)\* \(`?(\d+)`?\)", text, re.I)
        if m:
            level = "Campaign"
            entity_name = m.group(1)
            entity_id = m.group(2)
        details = text.replace("*", "").replace("`", "")
    elif cat == "campaigns":
        level = "Campaign"
        m = re.match(r"Campaign \*(.*?)\* \(`?(\d+)`?\):\s*(.*)", text)
        if m:
            entity_name = m.group(1)
            entity_id = m.group(2)
            rest = m.group(3)
            sm = re.search(r"primary=`?(\w+)`?", rest)
            if sm:
                status = sm.group(1)
            details = rest.replace("`", "")
    elif cat == "ad_groups":
        level = "Ad Group"
        m = re.match(r"Ad Group \*(.*?)\* in _(.*?)_:\s*`?(\w+)`?(.*)", text)
        if m:
            entity_name = f"{m.group(1)} (in {m.group(2)})"
            status = m.group(3)
            details = m.group(4).strip(" :—()").replace("`", "")
            if not details:
                details = f"Status: {status}"
    elif cat == "ads":
        level = "Ad"
        m = re.match(r"\*?(\w+)\*? Ad `?(\d+)`? in _(.*?)_(.*)", text)
        if m:
            status = m.group(1)
            entity_id = m.group(2)
            where = m.group(3)
            entity_name = f"Ad {entity_id} ({where})"
            rest = m.group(4).strip(" :—")
            details = rest.replace("`", "")

    return {
        "account_name": acct.get("name") or f"Account {acct.get('cid')}",
        "account_id": acct.get("cid", ""),
        "in_roster": "Yes" if acct.get("in_roster") else "No",
        "category": cat.replace("_", " ").title(),
        "level": level,
        "status": status,
        "entity_name": entity_name,
        "entity_id": entity_id,
        "details": details,
        "recent_spend": acct.get("recent_cost", 0.0),
        "prior_spend": acct.get("prior_cost", 0.0),
    }


def parse_meta_issue(acct: dict, cat: str, raw_text: str) -> dict:
    text = raw_text.strip()
    status = "FLAGGED"
    level = "Account"
    entity_name = acct.get("name") or acct.get("act_id")
    entity_id = acct.get("act_id", "")
    details = text

    if cat == "account":
        level = "Account"
        if "DISABLED" in text:
            status = "DISABLED"
        elif "UNSETTLED" in text:
            status = "UNSETTLED"
        elif "Spend cap" in text:
            status = "SPEND_CAP_REACHED"
        details = text.replace("*", "").replace("`", "")
    elif cat == "delivery":
        level = "Delivery"
        status = "STOPPED_DELIVERING"
        details = text.replace("*", "").replace("`", "")
    elif cat == "campaigns":
        level = "Campaign"
        m = re.match(r"Campaign \*(.*?)\* \(`?(\d+)`?\):\s*(.*)", text)
        if m:
            entity_name = m.group(1)
            entity_id = m.group(2)
            rest = m.group(3)
            sm = re.search(r"effective_status=`?(\w+)`?", rest)
            if sm:
                status = sm.group(1)
            details = rest.replace("`", "")
    elif cat == "adsets":
        level = "Ad Set"
        m = re.match(r"Ad Set \*(.*?)\* in _(.*?)_:\s*`?(\w+)`?(.*)", text)
        if m:
            entity_name = f"{m.group(1)} (in {m.group(2)})"
            status = m.group(3)
            details = m.group(4).strip(" :—()").replace("`", "")
    elif cat == "ads":
        level = "Ad"
        m = re.match(r"\*?(\w+)\*? Ad \*(.*?)\* \(`?(\d+)`?\) in _(.*?)_(.*)", text)
        if m:
            status = m.group(1)
            ad_name = m.group(2)
            entity_id = m.group(3)
            where = m.group(4)
            entity_name = f"{ad_name} ({where})"
            rest = m.group(5).strip(" :—")
            details = rest.replace("`", "")
        else:
            sm = re.match(r"\*?(\w+)\*? Ad `?(\d+)`? in _(.*?)_(.*)", text)
            if sm:
                status = sm.group(1)
                entity_id = sm.group(2)
                where = sm.group(3)
                entity_name = f"Ad {entity_id} ({where})"
                rest = sm.group(4).strip(" :—")
                details = rest.replace("`", "")

    return {
        "account_name": acct.get("name") or acct.get("act_id"),
        "account_id": acct.get("act_id", ""),
        "in_roster": "Yes" if acct.get("in_roster") else "No",
        "category": cat.replace("_", " ").title(),
        "level": level,
        "status": status,
        "entity_name": entity_name,
        "entity_id": entity_id,
        "details": details,
        "recent_spend": acct.get("recent_cost", 0.0),
        "prior_spend": acct.get("prior_cost", 0.0),
    }


def build_sheet_payload(
    payload: dict,
    all_google: list[dict] | None = None,
    all_meta: list[dict] | None = None,
) -> list[dict]:
    """Build the batch update range payload for all 4 spreadsheet tabs."""
    ts = payload.get("generated_at", "")[:19].replace("T", " ")
    dates = payload.get("dates", {})
    g_flagged = payload.get("google", [])
    m_flagged = payload.get("meta", [])

    g_scanned_count = payload.get("google_scanned_count", len(all_google or g_flagged))
    m_scanned_count = payload.get("meta_scanned_count", len(all_meta or m_flagged))

    batch_ranges = []

    # -------------------------------------------------------------
    # TAB 1: EXECUTIVE SUMMARY
    # -------------------------------------------------------------
    # Identify Critical Issues
    critical_rows = []
    for g in g_flagged:
        iss = g.get("issues", {})
        if iss.get("delivery") or "SUSPENDED" in str(g.get("status")):
            for d in iss.get("delivery", []):
                critical_rows.append([
                    "Google Ads",
                    g.get("name"),
                    g.get("cid"),
                    "Yes" if g.get("in_roster") else "No",
                    "STOPPED DELIVERY",
                    f"${g.get('recent_cost', 0):,.2f}",
                    f"${g.get('prior_cost', 0):,.2f}",
                    d.replace("*", "").replace("`", ""),
                ])
            if "SUSPENDED" in str(g.get("status")):
                critical_rows.append([
                    "Google Ads",
                    g.get("name"),
                    g.get("cid"),
                    "Yes" if g.get("in_roster") else "No",
                    "SUSPENDED",
                    f"${g.get('recent_cost', 0):,.2f}",
                    f"${g.get('prior_cost', 0):,.2f}",
                    "Account is SUSPENDED in Google Ads",
                ])

    for m in m_flagged:
        iss = m.get("issues", {})
        code = m.get("status_code", 1)
        if iss.get("delivery") or code in (2, 3) or "Spend cap" in str(iss.get("account", [])):
            for d in iss.get("delivery", []):
                critical_rows.append([
                    "Meta Ads",
                    m.get("name"),
                    m.get("act_id"),
                    "Yes" if m.get("in_roster") else "No",
                    "STOPPED DELIVERY",
                    f"${m.get('recent_cost', 0):,.2f}",
                    f"${m.get('prior_cost', 0):,.2f}",
                    d.replace("*", "").replace("`", ""),
                ])
            for a in iss.get("account", []):
                clean_a = a.replace("*", "").replace("`", "")
                if code == 2 or "DISABLED" in clean_a:
                    critical_rows.append([
                        "Meta Ads",
                        m.get("name"),
                        m.get("act_id"),
                        "Yes" if m.get("in_roster") else "No",
                        "DISABLED",
                        f"${m.get('recent_cost', 0):,.2f}",
                        f"${m.get('prior_cost', 0):,.2f}",
                        clean_a,
                    ])
                elif code == 3 or "UNSETTLED" in clean_a:
                    critical_rows.append([
                        "Meta Ads",
                        m.get("name"),
                        m.get("act_id"),
                        "Yes" if m.get("in_roster") else "No",
                        "UNSETTLED (Payment Error)",
                        f"${m.get('recent_cost', 0):,.2f}",
                        f"${m.get('prior_cost', 0):,.2f}",
                        clean_a,
                    ])
                elif "Spend cap" in clean_a:
                    critical_rows.append([
                        "Meta Ads",
                        m.get("name"),
                        m.get("act_id"),
                        "Yes" if m.get("in_roster") else "No",
                        "SPEND CAP EXHAUSTED",
                        f"${m.get('recent_cost', 0):,.2f}",
                        f"${m.get('prior_cost', 0):,.2f}",
                        clean_a,
                    ])

    exec_rows = [
        ["Agent Q — Daily Ad Account Health & Error Scan", "", "", "", "", "", "", "", "", "", "", "", "", ""],
        [
            f"Last Updated: {ts} | Delivery Window: {dates.get('recent_start')} to {dates.get('recent_end')} (2d) vs {dates.get('prior_start')} to {dates.get('prior_end')} (prior 7d)",
            "", "", "", "", "", "", "", "", "", "", "", "", "",
        ],
        [
            f"Google Scanned: {g_scanned_count} | Meta Scanned: {m_scanned_count} | Flagged Accounts: {len(g_flagged) + len(m_flagged)} (Google: {len(g_flagged)}, Meta: {len(m_flagged)})",
            "", "", "", "", "", "", "", "", "", "", "", "", "",
        ],
        ["", "", "", "", "", "", "", "", "", "", "", "", "", ""],
        ["🚨 CRITICAL DELIVERY & ACCOUNT BLOCKS (Immediate Attention Required)", "", "", "", "", "", "", "", "", "", "", "", "", ""],
        ["Platform", "Account Name", "Account ID", "In Client Roster?", "Severity / Block", "2d Spend ($)", "Prior 7d Spend ($)", "Error / Alert Description", "", "", "", "", "", ""],
    ]

    if not critical_rows:
        exec_rows.append([
            "—", "All active accounts serving normally", "—", "—", "HEALTHY", "—", "—",
            "No account suspensions, payment failures, or sudden delivery stops detected.", "", "", "", "", "", "",
        ])
    else:
        for cr in critical_rows:
            exec_rows.append(cr + ["", "", "", "", "", ""])

    exec_rows.extend([
        ["", "", "", "", "", "", "", "", "", "", "", "", "", ""],
        ["📊 ALL FLAGGED ACCOUNTS OVERVIEW", "", "", "", "", "", "", "", "", "", "", "", "", ""],
        [
            "Platform", "Account Name", "Account ID", "In Client Roster?", "Account Status",
            "2-Day Spend ($)", "Prior 7-Day Spend ($)", "Account/Billing Issues",
            "Delivery Alerts", "Ad Policy / Issues", "Campaign Status", "Ad Group / Set Status",
            "Total Issues", "Detailed Issues Link",
        ],
    ])

    all_flagged_summary = []
    for g in g_flagged:
        iss = g.get("issues", {})
        cnt_acct = len(iss.get("account", []))
        cnt_del = len(iss.get("delivery", []))
        cnt_ads = len(iss.get("ads", []))
        cnt_camp = len(iss.get("campaigns", []))
        cnt_ag = len(iss.get("ad_groups", []))
        tot = cnt_acct + cnt_del + cnt_ads + cnt_camp + cnt_ag
        all_flagged_summary.append({
            "platform": "Google Ads",
            "name": g.get("name"),
            "id": g.get("cid"),
            "in_roster": g.get("in_roster", False),
            "status": g.get("status"),
            "recent_cost": g.get("recent_cost", 0.0),
            "prior_cost": g.get("prior_cost", 0.0),
            "cnt_acct": cnt_acct,
            "cnt_del": cnt_del,
            "cnt_ads": cnt_ads,
            "cnt_camp": cnt_camp,
            "cnt_sub": cnt_ag,
            "total": tot,
            "link": f'=HYPERLINK("#gid={GID_GADS_ISSUES}", "→ View Google Issues")',
        })

    for m in m_flagged:
        iss = m.get("issues", {})
        cnt_acct = len(iss.get("account", []))
        cnt_del = len(iss.get("delivery", []))
        cnt_ads = len(iss.get("ads", []))
        cnt_camp = len(iss.get("campaigns", []))
        cnt_adset = len(iss.get("adsets", []))
        tot = cnt_acct + cnt_del + cnt_ads + cnt_camp + cnt_adset
        all_flagged_summary.append({
            "platform": "Meta Ads",
            "name": m.get("name"),
            "id": m.get("act_id"),
            "in_roster": m.get("in_roster", False),
            "status": f"code={m.get('status_code')}",
            "recent_cost": m.get("recent_cost", 0.0),
            "prior_cost": m.get("prior_cost", 0.0),
            "cnt_acct": cnt_acct,
            "cnt_del": cnt_del,
            "cnt_ads": cnt_ads,
            "cnt_camp": cnt_camp,
            "cnt_sub": cnt_adset,
            "total": tot,
            "link": f'=HYPERLINK("#gid={GID_META_ISSUES}", "→ View Meta Issues")',
        })

    # Sort flagged accounts: Roster accounts first, then spend descending
    all_flagged_summary.sort(key=lambda x: (not x["in_roster"], -x["recent_cost"], -x["prior_cost"]))

    for row in all_flagged_summary:
        exec_rows.append([
            row["platform"],
            row["name"],
            row["id"],
            "Yes" if row["in_roster"] else "No",
            row["status"],
            f"${row['recent_cost']:,.2f}",
            f"${row['prior_cost']:,.2f}",
            row["cnt_acct"],
            row["cnt_del"],
            row["cnt_ads"],
            row["cnt_camp"],
            row["cnt_sub"],
            row["total"],
            row["link"],
        ])

    batch_ranges.append({
        "range": f"'Executive Summary'!A1:N{len(exec_rows)}",
        "values": exec_rows,
    })

    # -------------------------------------------------------------
    # TAB 2: GOOGLE ADS ISSUES
    # -------------------------------------------------------------
    g_parsed_rows = []
    for g in g_flagged:
        for cat, items in g.get("issues", {}).items():
            for it in items:
                g_parsed_rows.append(parse_google_issue(g, cat, it))

    # Sort: Roster first, then severity (DISAPPROVED / NOT_ELIGIBLE first), then spend
    SEV_ORDER = {"SUSPENDED": 1, "STOPPED_DELIVERING": 2, "DISAPPROVED": 3, "NOT_ELIGIBLE": 4, "LIMITED": 5, "APPROVED_LIMITED": 6}
    g_parsed_rows.sort(key=lambda x: (
        x["in_roster"] != "Yes",
        SEV_ORDER.get(x["status"], 9),
        -x["recent_spend"],
    ))

    gads_headers = [
        "Account Name", "Customer ID (CID)", "In Roster", "Category", "Level",
        "Entity Name / Where", "Entity ID", "Status / Severity",
        "Details / Policy Topics / Reasons", "2d Spend ($)", "Prior 7d Spend ($)",
    ]
    gads_rows = [
        ["Google Ads — Active Account, Campaign, Ad Group & Ad Errors", "", "", "", "", "", "", "", "", "", ""],
        [f"MCC: 5671434588 | Last Updated: {ts} | Total Flagged Accounts: {len(g_flagged)} | Total Issues: {len(g_parsed_rows)}", "", "", "", "", "", "", "", "", "", ""],
        ["", "", "", "", "", "", "", "", "", "", ""],
        gads_headers,
    ]

    for p in g_parsed_rows:
        gads_rows.append([
            p["account_name"],
            p["account_id"],
            p["in_roster"],
            p["category"],
            p["level"],
            p["entity_name"],
            p["entity_id"],
            p["status"],
            p["details"],
            f"${p['recent_spend']:,.2f}",
            f"${p['prior_spend']:,.2f}",
        ])

    batch_ranges.append({
        "range": f"'Google Ads Issues'!A1:K{len(gads_rows)}",
        "values": gads_rows,
    })

    # -------------------------------------------------------------
    # TAB 3: META ADS ISSUES
    # -------------------------------------------------------------
    m_parsed_rows = []
    for m in m_flagged:
        for cat, items in m.get("issues", {}).items():
            for it in items:
                m_parsed_rows.append(parse_meta_issue(m, cat, it))

    M_SEV_ORDER = {"DISABLED": 1, "UNSETTLED": 2, "STOPPED_DELIVERING": 3, "SPEND_CAP_REACHED": 4, "DISAPPROVED": 5, "WITH_ISSUES": 6}
    m_parsed_rows.sort(key=lambda x: (
        x["in_roster"] != "Yes",
        M_SEV_ORDER.get(x["status"], 9),
        -x["recent_spend"],
    ))

    meta_headers = [
        "Account Name", "Account ID", "In Roster", "Category", "Level",
        "Entity Name / Where", "Entity ID", "Status / Severity",
        "Review Feedback / Error Summary / Reasons", "2d Spend ($)", "Prior 7d Spend ($)",
    ]
    meta_rows = [
        ["Meta Ads — Active Account, Campaign, Ad Set & Ad Errors", "", "", "", "", "", "", "", "", "", ""],
        [f"System User Scanned Accounts | Last Updated: {ts} | Total Flagged Accounts: {len(m_flagged)} | Total Issues: {len(m_parsed_rows)}", "", "", "", "", "", "", "", "", "", ""],
        ["", "", "", "", "", "", "", "", "", "", ""],
        meta_headers,
    ]

    for p in m_parsed_rows:
        meta_rows.append([
            p["account_name"],
            p["account_id"],
            p["in_roster"],
            p["category"],
            p["level"],
            p["entity_name"],
            p["entity_id"],
            p["status"],
            p["details"],
            f"${p['recent_spend']:,.2f}",
            f"${p['prior_spend']:,.2f}",
        ])

    batch_ranges.append({
        "range": f"'Meta Ads Issues'!A1:K{len(meta_rows)}",
        "values": meta_rows,
    })

    # -------------------------------------------------------------
    # TAB 4: ALL ACCOUNTS OVERVIEW
    # -------------------------------------------------------------
    overview_headers = [
        "Platform", "Account Name", "Account ID", "In Client Roster?", "Account Status",
        "2-Day Spend ($)", "Prior 7-Day Spend ($)", "Health Status", "Issue Count",
    ]
    overview_rows = [
        ["All Scanned Accounts — Master Roster & Health Status", "", "", "", "", "", "", "", ""],
        [f"Total Accounts Monitored: {g_scanned_count + m_scanned_count} ({g_scanned_count} Google, {m_scanned_count} Meta) | Scan Date: {ts}", "", "", "", "", "", "", "", ""],
        ["", "", "", "", "", "", "", "", ""],
        overview_headers,
    ]

    all_accts_combined = []
    if all_google:
        for g in all_google:
            iss_cnt = sum(len(v) for v in g.get("issues", {}).values())
            all_accts_combined.append({
                "platform": "Google Ads",
                "name": g.get("name") or f"Account {g.get('cid')}",
                "id": g.get("cid"),
                "in_roster": g.get("in_roster", False),
                "status": g.get("status", "ENABLED"),
                "recent_cost": g.get("recent_cost", 0.0),
                "prior_cost": g.get("prior_cost", 0.0),
                "health": "Needs Attention" if iss_cnt > 0 else "Healthy",
                "issue_count": iss_cnt,
            })
    else:
        for g in g_flagged:
            iss_cnt = sum(len(v) for v in g.get("issues", {}).values())
            all_accts_combined.append({
                "platform": "Google Ads",
                "name": g.get("name"),
                "id": g.get("cid"),
                "in_roster": g.get("in_roster", False),
                "status": g.get("status"),
                "recent_cost": g.get("recent_cost", 0.0),
                "prior_cost": g.get("prior_cost", 0.0),
                "health": "Needs Attention",
                "issue_count": iss_cnt,
            })

    if all_meta:
        for m in all_meta:
            iss_cnt = sum(len(v) for v in m.get("issues", {}).values())
            code = m.get("status_code", 1)
            st_str = "ACTIVE" if code == 1 else f"code={code}"
            all_accts_combined.append({
                "platform": "Meta Ads",
                "name": m.get("name") or m.get("act_id"),
                "id": m.get("act_id"),
                "in_roster": m.get("in_roster", False),
                "status": st_str,
                "recent_cost": m.get("recent_cost", 0.0),
                "prior_cost": m.get("prior_cost", 0.0),
                "health": "Needs Attention" if iss_cnt > 0 else "Healthy",
                "issue_count": iss_cnt,
            })
    else:
        for m in m_flagged:
            iss_cnt = sum(len(v) for v in m.get("issues", {}).values())
            code = m.get("status_code", 1)
            all_accts_combined.append({
                "platform": "Meta Ads",
                "name": m.get("name"),
                "id": m.get("act_id"),
                "in_roster": m.get("in_roster", False),
                "status": f"code={code}",
                "recent_cost": m.get("recent_cost", 0.0),
                "prior_cost": m.get("prior_cost", 0.0),
                "health": "Needs Attention",
                "issue_count": iss_cnt,
            })

    all_accts_combined.sort(key=lambda x: (x["platform"], not x["in_roster"], x["name"].lower()))

    for a in all_accts_combined:
        overview_rows.append([
            a["platform"],
            a["name"],
            a["id"],
            "Yes" if a["in_roster"] else "No",
            a["status"],
            f"${a['recent_cost']:,.2f}",
            f"${a['prior_cost']:,.2f}",
            a["health"],
            a["issue_count"],
        ])

    batch_ranges.append({
        "range": f"'All Accounts Overview'!A1:I{len(overview_rows)}",
        "values": overview_rows,
    })

    return batch_ranges


def format_spreadsheet_tabs() -> None:
    """Applies freezing, navy blue header colors, alternating color banding to all tabs."""
    def _style_tab(tab_name: str, freeze_row: int, max_row: int, max_col: str, header_color: dict):
        # 1. Freeze top rows
        _gog(["sheets", "freeze", SPREADSHEET_ID, f"--sheet={tab_name}", f"--rows={freeze_row}", "--json"])

        # 2. Format header row
        _gog([
            "sheets", "format", SPREADSHEET_ID, f"'{tab_name}'!A{freeze_row}:{max_col}{freeze_row}",
            f"--format-json={json.dumps({'backgroundColor': header_color, 'textFormat': {'bold': True, 'foregroundColor': {'red': 1, 'green': 1, 'blue': 1}}})}",
            "--json",
        ])

        # 3. Apply alternating color banding (from header row to end of data)
        try:
            _gog(["sheets", "banding", "set", SPREADSHEET_ID, f"'{tab_name}'!A{freeze_row}:{max_col}{max(max_row, freeze_row + 10)}", "--json"])
        except Exception:
            pass

    navy_header = {"red": 0.12, "green": 0.31, "blue": 0.47}
    slate_header = {"red": 0.20, "green": 0.29, "blue": 0.37}
    red_header = {"red": 0.65, "green": 0.15, "blue": 0.15}

    # Format Executive Summary headers
    _gog(["sheets", "freeze", SPREADSHEET_ID, "--sheet=Executive Summary", "--rows=6", "--json"])
    _gog([
        "sheets", "format", SPREADSHEET_ID, "'Executive Summary'!A6:H6",
        f"--format-json={json.dumps({'backgroundColor': red_header, 'textFormat': {'bold': True, 'foregroundColor': {'red': 1, 'green': 1, 'blue': 1}}})}",
        "--json",
    ])
    _gog([
        "sheets", "format", SPREADSHEET_ID, "'Executive Summary'!A10:N10",
        f"--format-json={json.dumps({'backgroundColor': navy_header, 'textFormat': {'bold': True, 'foregroundColor': {'red': 1, 'green': 1, 'blue': 1}}})}",
        "--json",
    ])

    # Format Google Ads Issues
    _style_tab("Google Ads Issues", freeze_row=4, max_row=200, max_col="K", header_color=navy_header)

    # Format Meta Ads Issues
    _style_tab("Meta Ads Issues", freeze_row=4, max_row=300, max_col="K", header_color=navy_header)

    # Format All Accounts Overview
    _style_tab("All Accounts Overview", freeze_row=4, max_row=250, max_col="I", header_color=slate_header)


def publish_to_google_sheet(
    payload: dict,
    all_google: list[dict] | None = None,
    all_meta: list[dict] | None = None,
) -> str:
    """Wipes previous data, pushes fresh data to Google Sheet, formats tabs, returns URL."""
    print("Clearing previous data from Google Sheet...")
    clear_tab_data()

    print("Building fresh report payload...")
    batch_ranges = build_sheet_payload(payload, all_google, all_meta)

    with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
        json.dump(batch_ranges, f)
        temp_data_path = f.name

    try:
        print(f"Writing {len(batch_ranges)} tabs to Google Sheet ({SPREADSHEET_ID})...")
        code, stdout, stderr = _gog([
            "sheets", "batch-update", SPREADSHEET_ID,
            f"--data-json=@{temp_data_path}",
            "--input=USER_ENTERED",
            "--json",
        ])
        if code != 0:
            print(f"Error in batch update: {stderr or stdout}", file=sys.stderr)
            raise RuntimeError(f"Failed to update Google Sheet: {stderr or stdout}")
        print("Successfully updated all data in Google Sheet!")
    finally:
        if os.path.exists(temp_data_path):
            os.remove(temp_data_path)

    print("Applying styling and freezing to Google Sheet tabs...")
    try:
        format_spreadsheet_tabs()
    except Exception as e:
        print(f"Warning during formatting: {e}", file=sys.stderr)

    return SPREADSHEET_URL


if __name__ == "__main__":
    scan_json = MEMORY_DIR / "last-scan.json"
    if not scan_json.exists():
        scan_files = sorted(RUNS_DIR.glob("*-scan.json"), key=lambda p: p.stat().st_mtime, reverse=True)
        if not scan_files:
            print("No scan JSON found in memory/ or runs/", file=sys.stderr)
            sys.exit(1)
        scan_json = scan_files[0]

    data = json.loads(scan_json.read_text())
    url = publish_to_google_sheet(data)
    print(f"Report successfully published to Google Sheet: {url}")
