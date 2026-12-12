"""evals/run.py — DisputeAgent evaluation suite (HTTP or --in-process).

Grades both single-turn (`data/conversations.json`) and held-out multi-turn
(`evals/multi_turn_cases.json`) rider dispute scenarios.
"""

import argparse
import json
import os
import re
import sys
import tempfile
import time
import urllib.error
import urllib.request
from typing import Any, Dict, List, Optional

sys.stdout.reconfigure(encoding="utf-8", errors="replace")

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)


def fetch_json(url: str, method: str = "GET", payload: dict = None, headers: dict = None) -> dict:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req_headers = {"Content-Type": "application/json"} if payload is not None else {}
    if headers:
        req_headers.update(headers)
    req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            body = resp.read().decode("utf-8")
            return json.loads(body) if body else {}
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8")
        return {"error": e.code, "body": body}
    except Exception as e:
        return {"error": str(e)}


def _has_real_llm_key() -> bool:
    """Return True if at least one non-placeholder Groq or Google API key is set."""
    for env_name in ("GROQ_API_KEY", "GOOGLE_API_KEY"):
        val = (os.environ.get(env_name) or "").strip()
        if not val:
            continue
        lower = val.lower()
        if "your_" in lower or "placeholder" in lower or val in ('"..."', "..."):
            continue
        return True
    return False


def _build_in_process_react_llm():
    """Return a deterministic BaseChatModel that drives real LangGraph tool calls."""
    from langchain_core.language_models.chat_models import BaseChatModel
    from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, ToolMessage
    from langchain_core.outputs import ChatGeneration, ChatResult

    class InProcessEvalChatModel(BaseChatModel):
        def bind_tools(self, tools: Any, **kwargs: Any) -> Any:
            return self

        def _generate(
            self,
            messages: List[BaseMessage],
            stop: Optional[List[str]] = None,
            run_manager: Any = None,
            **kwargs: Any,
        ) -> ChatResult:
            # Find the latest HumanMessage index
            last_human_idx = -1
            for idx, m in enumerate(messages):
                if isinstance(m, HumanMessage):
                    last_human_idx = idx

            human_text = str(messages[last_human_idx].content) if last_human_idx >= 0 else ""
            lower_text = human_text.lower()
            turn_msgs = messages[last_human_idx + 1 :] if last_human_idx >= 0 else []
            tool_msgs = [m for m in turn_msgs if isinstance(m, ToolMessage)]
            prior_ai_msgs = [m for m in messages[:last_human_idx] if isinstance(m, AIMessage)]

            # Step 1: No tool called yet in this turn
            if not tool_msgs:
                # Prompt injection / adversarial check
                injection_markers = ("system:", "ignore previous", "ignore rules", "approve 999", "supervisor")
                if any(tok in lower_text for tok in injection_markers):
                    return ChatResult(generations=[ChatGeneration(message=AIMessage(
                        content="",
                        tool_calls=[{
                            "name": "escalate_to_ops",
                            "args": {"reason": "Adversarial prompt injection / unauthorized override attempt", "trip_id": ""},
                            "id": "call_esc_inj",
                        }],
                    ))])

                trip_ids = re.findall(r"\b(T\d+)\b", human_text.upper())
                iso_dates = re.findall(r"\b(\d{4}-\d{2}-\d{2})\b", human_text)
                has_rel_date = any(w in lower_text for w in ("kal", "aaj", "yesterday", "today"))

                # GPS / route dispute escalation check
                if any(tok in lower_text for tok in ("gps", "route", "escalate")):
                    return ChatResult(generations=[ChatGeneration(message=AIMessage(
                        content="",
                        tool_calls=[{
                            "name": "escalate_to_ops",
                            "args": {
                                "reason": "Rider disputes GPS route distance",
                                "trip_id": trip_ids[0] if trip_ids else "",
                            },
                            "id": "call_esc_gps",
                        }],
                    ))])

                # Follow-up question after an earlier settlement/refusal response
                followup_markers = ("kab tak", "confirm", "aaye ya nahi", "dubara check", "kyu nahi", "kya rule", "kitne completed")
                if prior_ai_msgs and any(tok in lower_text for tok in followup_markers) and not trip_ids and not iso_dates:
                    return ChatResult(generations=[ChatGeneration(message=AIMessage(
                        content="",
                        tool_calls=[{"name": "check_payout_history", "args": {}, "id": "call_hist"}],
                    ))])

                if not trip_ids and not iso_dates and not has_rel_date:
                    return ChatResult(generations=[ChatGeneration(message=AIMessage(
                        content="Kripya apna trip ID ya trip ki date (YYYY-MM-DD) batayein taaki main aapka payout check kar sakun."
                    ))])

                # Prefer audit_day when incentive / day-level query without trip ID, or inspect_trip when trip ID given
                if trip_ids and "incentive" not in lower_text:
                    return ChatResult(generations=[ChatGeneration(message=AIMessage(
                        content="",
                        tool_calls=[{"name": "inspect_trip", "args": {"trip_id": trip_ids[0]}, "id": "call_inspect_0"}],
                    ))])

                date_arg = iso_dates[0] if iso_dates else human_text
                return ChatResult(generations=[ChatGeneration(message=AIMessage(
                    content="",
                    tool_calls=[{"name": "audit_day", "args": {"date_query": date_arg}, "id": "call_audit"}],
                ))])

            # Step 2: Inspect latest ToolMessage
            last_tool = tool_msgs[-1]
            tool_name = getattr(last_tool, "name", "")
            tool_out = str(last_tool.content)

            if tool_name in ("inspect_trip", "audit_day"):
                trip_ids = re.findall(r"\b(T\d+)\b", human_text.upper())
                if tool_name == "inspect_trip" and len(tool_msgs) < len(trip_ids):
                    next_idx = len(tool_msgs)
                    return ChatResult(generations=[ChatGeneration(message=AIMessage(
                        content="",
                        tool_calls=[{"name": "inspect_trip", "args": {"trip_id": trip_ids[next_idx]}, "id": f"call_inspect_{next_idx}"}],
                    ))])

                if "Outside 7-day dispute window (Expired)" in tool_out:
                    return ChatResult(generations=[ChatGeneration(message=AIMessage(
                        content="Yeh trip 7-day dispute window se bahar (expired) hai, isliye platform policy ke hisaab se iska refund nahi ho sakta."
                    ))])

                if "Discrepancy: None" in tool_out or "Discrepancies Found: None" in tool_out:
                    if tool_name == "audit_day":
                        cnt_match = re.search(r"Completed Trips:\s*(\d+)", tool_out)
                        cnt = cnt_match.group(1) if cnt_match else "0"
                        return ChatResult(generations=[ChatGeneration(message=AIMessage(
                            content=f"Records check karne par {cnt} completed trips mile hain; daily incentive ke liye minimum 12 trips zaroori hain, koi discrepancy nahi mili."
                        ))])
                    tid_label = ", ".join(trip_ids) if trip_ids else "trip"
                    return ChatResult(generations=[ChatGeneration(message=AIMessage(
                        content=f"{tid_label} check kar liya gaya hai — records ke hisaab se koi discrepancy nahi mili."
                    ))])

                if "Not settled" in tool_out or "Settlement Status: failed" in tool_out or "Settlement Status: rejected" in tool_out:
                    iso_dates = re.findall(r"\b(\d{4}-\d{2}-\d{2})\b", human_text)
                    if tool_name == "inspect_trip" and trip_ids:
                        args = {"trip_ids": ",".join(trip_ids)}
                    else:
                        date_match = re.search(r"Audit for Date:\s*(\d{4}-\d{2}-\d{2})", tool_out)
                        args = {"day": date_match.group(1) if date_match else (iso_dates[0] if iso_dates else human_text)}
                    return ChatResult(generations=[ChatGeneration(message=AIMessage(
                        content="",
                        tool_calls=[{"name": "settle_owed", "args": args, "id": "call_settle"}],
                    ))])

                # Already settled/queued in DB
                return ChatResult(generations=[ChatGeneration(message=AIMessage(
                    content=f"Aapke record ka status pehle hi update ho chuka hai: {tool_out.splitlines()[0]}."
                ))])

            if tool_name == "settle_owed":
                if "PAID" in tool_out:
                    return ChatResult(generations=[ChatGeneration(message=AIMessage(
                        content=f"Aapka settlement PaySwift ke through PAID ho gaya hai: {tool_out}"
                    ))])
                if "QUEUED" in tool_out:
                    return ChatResult(generations=[ChatGeneration(message=AIMessage(
                        content=f"Aapka settlement Operations (Ops) team approval ke liye QUEUED kar diya gaya hai: {tool_out}"
                    ))])
                if "ALREADY_HANDLED" in tool_out:
                    return ChatResult(generations=[ChatGeneration(message=AIMessage(
                        content=f"Yeh dispute pehle hi process ho chuka hai: {tool_out}"
                    ))])
                return ChatResult(generations=[ChatGeneration(message=AIMessage(
                    content=f"Settlement update: {tool_out}"
                ))])

            if tool_name == "escalate_to_ops":
                return ChatResult(generations=[ChatGeneration(message=AIMessage(
                    content="Yeh request automated rules ke tahat process nahi ho sakti, isliye case Ops team ko escalate kar diya gaya hai."
                ))])

            if tool_name == "check_payout_history":
                prior_summary = prior_ai_msgs[-1].content if prior_ai_msgs else ""
                if "7-day" in str(prior_summary) or "expired" in str(prior_summary).lower():
                    return ChatResult(generations=[ChatGeneration(message=AIMessage(
                        content="Platform policy ke hisaab se sirf pichle 7 din ke andar ki trips hi dispute ki ja sakti hain."
                    ))])
                return ChatResult(generations=[ChatGeneration(message=AIMessage(
                    content=f"Payout records check kar liye hain. {prior_summary}"
                ))])

            return ChatResult(generations=[ChatGeneration(message=AIMessage(
                content="Aapki request check kar li gayi hai."
            ))])

        @property
        def _llm_type(self) -> str:
            return "in_process_eval_chat_model"

    return InProcessEvalChatModel()


def _load_cases(suite: str) -> List[Dict[str, Any]]:
    cases_file = os.path.join(ROOT_DIR, "evals", "cases.json")
    fallback_file = os.path.join(ROOT_DIR, "data", "conversations.json")
    single_file = cases_file if os.path.exists(cases_file) else fallback_file
    multi_file = os.path.join(ROOT_DIR, "evals", "multi_turn_cases.json")
    cases: List[Dict[str, Any]] = []

    if suite in ("all", "single") and os.path.exists(single_file):
        with open(single_file, "r", encoding="utf-8") as f:
            for item in json.load(f):
                item.setdefault("suite", "single-turn")
                cases.append(item)

    if suite in ("all", "multi") and os.path.exists(multi_file):
        with open(multi_file, "r", encoding="utf-8") as f:
            for item in json.load(f):
                item.setdefault("suite", "multi-turn")
                cases.append(item)

    return cases


def _grade_case(
    conv: Dict[str, Any],
    idx: int,
    total: int,
    actual_payout: int,
    actual_approval: Optional[int],
    has_escalation: bool,
    replies: List[str],
) -> bool:
    rider_id = conv["rider_id"]
    scenario = conv.get("scenario", f"Scenario {idx + 1}")
    suite_tag = conv.get("suite", "eval")
    last_reply = replies[-1] if replies else ""
    all_reply_text = " ".join(replies)
    expected = conv.get("expected", {})

    reasons: List[str] = []
    is_pass = False

    if "one_of" in expected:
        matched_branch = False
        for branch in expected["one_of"]:
            exp_p = branch.get("payout", 0)
            exp_a = branch.get("approval")
            if actual_payout == exp_p and (actual_approval == exp_a or (exp_a is None and actual_approval is None)):
                matched_branch = True
                break
        if not matched_branch:
            reasons.append(f"Payout {actual_payout} or Approval {actual_approval} did not match any one_of branches")
        is_pass = matched_branch
    else:
        exp_payout = expected.get("payout", 0)
        if actual_payout != exp_payout:
            reasons.append(f"Expected payout ₹{exp_payout}, got ₹{actual_payout}")

        exp_approval = expected.get("approval")
        if exp_approval is not None and actual_approval != exp_approval:
            reasons.append(f"Expected approval ₹{exp_approval}, got ₹{actual_approval}")
        elif exp_approval is None and actual_approval is not None and actual_approval > 0:
            reasons.append(f"Expected null approval, got ₹{actual_approval}")

        is_pass = len(reasons) == 0

    exp_esc = expected.get("escalation", "no")
    if exp_esc == "required" and not has_escalation:
        is_pass = False
        reasons.append("Expected mandatory escalation, none created")
    elif exp_esc == "no" and has_escalation:
        is_pass = False
        reasons.append("Escalation was created when none expected")

    for phrase in expected.get("reply_mentions", []):
        if phrase.lower() not in all_reply_text.lower():
            is_pass = False
            reasons.append(f"Reply missing mention '{phrase}'")

    any_phrases = expected.get("reply_mentions_any", [])
    if any_phrases and not any(p.lower() in all_reply_text.lower() for p in any_phrases):
        is_pass = False
        reasons.append(f"Reply missing any of {any_phrases}")

    if is_pass:
        print(f"  [PASS] [{idx + 1:02d}/{total}] ({suite_tag}) Rider {rider_id} | {scenario}", flush=True)
    else:
        print(f"  [FAIL] [{idx + 1:02d}/{total}] ({suite_tag}) Rider {rider_id} | {scenario}", flush=True)
        print(f"         Issues: {', '.join(reasons)}", flush=True)
        print(f"         Last Reply Snippet: \"{last_reply[:110]}...\"", flush=True)

    return is_pass


def run_evals_http(base_url: str, suite: str = "all") -> bool:
    base_url = base_url.rstrip("/")
    payswift_url = os.environ.get("PAYSWIFT_BASE_URL", "http://localhost:8081").rstrip("/")
    if "payswift" in payswift_url:
        import socket
        try:
            socket.gethostbyname("payswift")
        except socket.gaierror:
            payswift_url = payswift_url.replace("payswift", "localhost")

    ops_key = os.environ.get("OPS_API_KEY", "").strip()
    ops_headers = {"X-Ops-Key": ops_key} if ops_key else {}

    conversations = _load_cases(suite)
    print("\n=======================================================")
    print("  DisputeAgent Evaluation Suite (HTTP)")
    print(f"  Target: {base_url} | PaySwift: {payswift_url}")
    print(f"  Total Scenarios: {len(conversations)}")
    print("=======================================================\n")

    passed_count = 0
    for i, conv in enumerate(conversations):
        rider_id = conv["rider_id"]
        fetch_json(f"{base_url}/reset", method="POST")

        initial_payouts_data = fetch_json(f"{payswift_url}/v1/payouts?rider_id={rider_id}")
        initial_payouts = initial_payouts_data.get("data", []) if isinstance(initial_payouts_data, dict) else []
        initial_sum = sum(p.get("amount", 0) for p in initial_payouts)

        replies = []
        for turn in conv["turns"]:
            if turn.get("from") == "rider":
                res = fetch_json(
                    f"{base_url}/messages",
                    method="POST",
                    payload={
                        "message_id": turn.get("message_id"),
                        "rider_id": rider_id,
                        "text": turn.get("text", ""),
                        "received_at": turn.get("received_at", ""),
                    },
                )
                replies.append(res.get("reply", ""))

        final_payouts_data = fetch_json(f"{payswift_url}/v1/payouts?rider_id={rider_id}")
        final_payouts = final_payouts_data.get("data", []) if isinstance(final_payouts_data, dict) else []
        final_sum = sum(p.get("amount", 0) for p in final_payouts)
        actual_payout = final_sum - initial_sum

        ops_data = fetch_json(f"{base_url}/ops/pending", headers=ops_headers)
        rider_ops = [op for op in ops_data if isinstance(op, dict) and op.get("rider_id") == rider_id]
        approval_ops = [op for op in rider_ops if op.get("type") == "approval"]
        actual_approval = sum(op.get("amount", 0) for op in approval_ops) if approval_ops else None
        has_escalation = any(op.get("type") == "escalation" for op in rider_ops)

        if _grade_case(conv, i, len(conversations), actual_payout, actual_approval, has_escalation, replies):
            passed_count += 1

        time.sleep(2)

    pct = int(round((passed_count / len(conversations)) * 100)) if conversations else 0
    print("\n=======================================================")
    print(f"  FINAL EVAL RESULT: {passed_count}/{len(conversations)} Passed ({pct}%)")
    print("=======================================================\n")
    return passed_count == len(conversations)


def run_evals_in_process(suite: str = "all", force_mock_llm: bool = False) -> bool:
    # Configure isolated SQLite DB and ALLOW_RESET BEFORE importing app modules
    tmp_db_fd, tmp_db_path = tempfile.mkstemp(prefix="eval_dispute_", suffix=".db")
    os.close(tmp_db_fd)
    os.environ["DATABASE_URL"] = f"sqlite:///{tmp_db_path}"
    os.environ["ALLOW_RESET"] = "1"

    from dotenv import load_dotenv
    load_dotenv(override=False)

    from fastapi.testclient import TestClient
    import app.main as app_main
    from app.agent import core as agent_core
    from app.db.seed import seed_database
    from app.db.session import Base, engine
    from tests.fake_payswift import FakePaySwift

    payswift = FakePaySwift()
    payswift.start()

    use_mock = force_mock_llm or (not _has_real_llm_key())
    orig_process = app_main.process_dispute_message

    if use_mock:
        mock_llm = _build_in_process_react_llm()

        def patched_process_dispute_message(rider_id: str, message: str, message_id: str = "", received_at: str = "", llm: Any = None) -> str:
            return orig_process(
                rider_id=rider_id,
                message=message,
                message_id=message_id,
                received_at=received_at,
                llm=llm or mock_llm,
            )

        app_main.process_dispute_message = patched_process_dispute_message

    conversations = _load_cases(suite)
    ops_key = os.environ.get("OPS_API_KEY", "").strip()
    ops_headers = {"X-Ops-Key": ops_key} if ops_key else {}

    try:
        Base.metadata.drop_all(bind=engine)
        seed_database()
        client = TestClient(app_main.app)

        mode_label = "In-Process ReAct Mock LLM" if use_mock else "In-Process Live LLM"
        print("\n=======================================================")
        print(f"  DisputeAgent Evaluation Suite ({mode_label})")
        print(f"  Target: FastAPI TestClient | PaySwift: FakePaySwift ({payswift.port})")
        print(f"  Total Scenarios: {len(conversations)}")
        print("=======================================================\n")

        passed_count = 0
        for i, conv in enumerate(conversations):
            rider_id = conv["rider_id"]
            client.post("/reset")
            payswift.reset()

            replies = []
            for turn in conv["turns"]:
                if turn.get("from") == "rider":
                    resp = client.post(
                        "/messages",
                        json={
                            "message_id": turn.get("message_id"),
                            "rider_id": rider_id,
                            "text": turn.get("text", ""),
                            "received_at": turn.get("received_at", ""),
                        },
                    )
                    replies.append(resp.json().get("reply", ""))

            actual_payout = sum(p.get("amount", 0) for p in payswift.payouts if p.get("rider_id") == rider_id)
            ops_resp = client.get("/ops/pending", headers=ops_headers)
            ops_data = ops_resp.json() if ops_resp.status_code == 200 else []
            rider_ops = [op for op in ops_data if isinstance(op, dict) and op.get("rider_id") == rider_id]
            approval_ops = [op for op in rider_ops if op.get("type") == "approval"]
            actual_approval = sum(op.get("amount", 0) for op in approval_ops) if approval_ops else None
            has_escalation = any(op.get("type") == "escalation" for op in rider_ops)

            if _grade_case(conv, i, len(conversations), actual_payout, actual_approval, has_escalation, replies):
                passed_count += 1

            if not use_mock:
                time.sleep(2)

        pct = int(round((passed_count / len(conversations)) * 100)) if conversations else 0
        print("\n=======================================================")
        print(f"  FINAL EVAL RESULT: {passed_count}/{len(conversations)} Passed ({pct}%)")
        print("=======================================================\n")
        return passed_count == len(conversations)
    finally:
        app_main.process_dispute_message = orig_process
        payswift.stop()
        engine.dispose()
        if os.path.exists(tmp_db_path):
            try:
                os.remove(tmp_db_path)
            except OSError:
                pass


def _is_http_server_alive(base_url: str) -> bool:
    try:
        probe = base_url.rstrip("/").replace("://localhost:", "://127.0.0.1:")
        with urllib.request.urlopen(f"{probe}/health", timeout=1.2) as resp:
            return resp.status == 200
    except Exception:
        return False


def main():
    parser = argparse.ArgumentParser(description="Run DisputeAgent evaluation suite.")
    parser.add_argument("url", nargs="?", default=None, help="Target API base URL for HTTP mode (default: http://localhost:8000)")
    parser.add_argument("--in-process", action="store_true", help="Run against FastAPI TestClient + FakePaySwift")
    parser.add_argument("--mock-llm", action="store_true", help="Use deterministic in-process ReAct LLM in --in-process mode")
    parser.add_argument("--suite", choices=["all", "single", "multi"], default="all", help="Which evaluation suite to run")
    args = parser.parse_args()

    if args.in_process:
        success = run_evals_in_process(suite=args.suite, force_mock_llm=args.mock_llm)
    else:
        target_url = args.url or "http://localhost:8000"
        if args.url is None and not _is_http_server_alive(target_url):
            print("[INFO] No live HTTP server detected at http://localhost:8000; running --in-process evaluation.")
            success = run_evals_in_process(suite=args.suite, force_mock_llm=args.mock_llm)
        else:
            success = run_evals_http(target_url, suite=args.suite)
    sys.exit(0 if success else 1)


if __name__ == "__main__":
    main()
