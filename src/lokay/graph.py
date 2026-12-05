from copy import deepcopy
from dataclasses import replace
import re
from typing import assert_never

from lokay.scope import kind as change_kind
from lokay.gates import gate_rows
from lokay.types import (
    PLAN_RESET, Run, Event, EnteredNode, Planned, Synthesized, Built, Checked, Merged, Closed, Reopened, Failed,
    Retried, FixToBuild, Published, Fixed, RedMain, Updated, Dispatched, Progress, RepoSnapshot, Snapshot, Pick, pr_number,
    check_places, parse_finding,
)


FIX_ROUND_LIMIT = 8


def merge_allowed(state: dict, sha: str) -> bool:
    recorded = (state.get("verdict") if "last_check" not in state and "check_inputs" not in state
                else state.get("last_check")) or {}
    return bool(sha) and recorded.get("sha") == sha and recorded.get("result") == "merge"


def same_patch(state: dict, diff_fingerprint: str) -> bool:
    return bool(state.get("pr")) and state.get("replan_diff_fingerprint") == diff_fingerprint


def red_main_allows(status: dict, issue: int, children: list) -> bool:
    return status.get("status") != "red" or issue == status.get("issue") or issue in children


def question_rows(rows) -> bool:
    from lokay.review import rule_catalog

    kinds = rule_catalog()
    rules = {rule: kind for kind, rule in kinds.items()}
    return bool(rows) and all(
        (parse_finding(row).lens or row.get("warstwa") or rules.get(row.get("rule_id"))) in kinds
        and row.get("warstwa") in (None, "", "scope")
        for row in rows)


def reopen_pr_allowed(state: dict, pr: dict, issue_open: bool) -> bool:
    return (state.get("result") == "closed" and issue_open
            and pr.get("state", "OPEN") == "OPEN" and bool(pr.get("headRefOid"))
            and (pr["headRefOid"] != state.get("sha") or state.get("closed_on_github") is True))


def reopen_issue_allowed(state: dict, issue_open: bool, open_pr: bool,
                         closed_unmerged_pr: bool, merged_pr: bool) -> bool:
    return (state.get("result") == "closed" and issue_open and not open_pr and not merged_pr
            and (state.get("closed_on_github") is True or closed_unmerged_pr))


def step(run: Run, event: Event) -> Run:
    current = dict(run.state)
    if isinstance(event, Reopened):
        if (current.get("result") != "closed"
                and (not event.outcome.get("issue") or current.get("result") == "merged")
                and not event.outcome.get("main_sha")):
            return run
    elif current.get("result") == "closed":
        if set(event.fields) == {"cleanup"} and event.fields["cleanup"] in ("done", "failed") and not current.get("cleanup"):
            return Run.from_state({**current, "cleanup": event.fields["cleanup"]})
        return run
    fields = dict(event.fields)
    outcome = event.outcome
    match event:
        case Reopened():
            fields.update(result="check", node="check", sha=outcome.get("sha"), verdict=None,
                          failures=0, retry_at=0, reason=None, last_error=None,
                          waiting_on=None, awaiting=None, closed_on_github=None, fix_counts=[], no_progress=0)
            if outcome.get("issue"):
                fields.update(node="plan", pr=None, sha=None, **deepcopy(PLAN_RESET))
            else:
                fields["pr"] = outcome["pr"]
        case EnteredNode():
            fields["node"] = outcome["node"]
        case Failed():
            reason = outcome["reason"]
            failures = current.get("failures", 0) + 1
            transient = bool(re.search(
                r"timeout|timed out|connection|could not resolve host|network|HTTP 5\d\d|host probe",
                reason, re.IGNORECASE))
            to_plan = not event.plan_branch and not transient and (
                current.get("last_error") == reason or reason.startswith("fix_code")
                or "fix_removes_assertions" in reason)
            delay = min(3600, 60 * 2 ** min(failures - 1, 6)) if transient else 0
            fields.update(node="plan" if to_plan else current.get("node") or "check",
                          result="failed", reason=reason, last_error=None if to_plan else reason,
                          failures=failures, retry_at=event.ts + delay if delay else 0)
            if to_plan:
                fields.update(**deepcopy(PLAN_RESET))
        case Planned():
            fields.update(node="plan", **deepcopy(PLAN_RESET))
            fingerprint = fields.get("progress_diff_fingerprint", current.get("progress_diff_fingerprint"))
            if current.get("pr") and fingerprint is not None:
                fields["replan_diff_fingerprint"] = fingerprint
        case Built():
            if outcome.get("same_patch"):
                fields.update(node="plan", result="same_patch", same_main_sha=outcome["main_sha"],
                              replan_diff_fingerprint=None, reason="same patch after replan", retry_at=0)
            elif outcome.get("no_changes"):
                fields.update(node="build", result="empty_patch" if current.get("empty_main_sha") == outcome["main_sha"] else "parked",
                              empty_main_sha=outcome["main_sha"], reason="empty patch", retry_at=0,
                              h2_patch=None, h2_start=None, h2_context=None, h2_committed=None,
                              h2_published=False)
            elif outcome.get("result") == "failed":
                fields.update(node="plan", **deepcopy(PLAN_RESET),
                              result="failed", reason=outcome.get("reason") or "build failed",
                              failures=current.get("failures", 0) + 1, retry_at=0)
            elif outcome.get("result") == "done":
                fields.update(failures=0, reason=None, retry_at=0, build_note=None, previous_head=None,
                              pi_response=outcome.get("pi_response") or "")
        case Retried():
            fields.update(failures=0, retry_at=0, reason=None)
        case FixToBuild():
            fields.update(node="build", result="running", reason=None, failures=0, retry_at=0)
        case Synthesized():
            if outcome.get("next") == "ok":
                fields.update(node="build", plan_phase=None, plan_prompt=None)
        case Published():
            if outcome.get("result") == "pr_open":
                fields.update(node="check", verdict=None)
        case Checked():
            fields["node"] = outcome["result"]
            places = check_places(outcome)
            previous = current.get("check_places") or {}
            fields["check_places"] = {"sha": outcome.get("sha"), "keys": places}
            repeated = ({tuple(key) for key in places}
                        == {tuple(key) for key in previous.get("keys") or ()})
            after_fix = bool(previous.get("sha") and outcome.get("sha")
                             and previous["sha"] != outcome["sha"])
            if (outcome["result"] == "fix" and repeated and after_fix
                    and gate_rows(outcome.get("uwagi"))):
                fields.update(node="plan", **deepcopy(PLAN_RESET), reason="same rule at same place after Fix")
            elif (outcome["result"] == "fix" and repeated and after_fix
                  and question_rows(outcome.get("uwagi"))):
                fields.update(node="check", dispute_pending=True,
                              reason="same LLM question at same place after Fix")
            elif outcome["result"] == "fix":
                rounds = current.get("fix_rounds", 0) + 1
                fields["fix_rounds"] = rounds
                if rounds >= FIX_ROUND_LIMIT and not gate_rows(outcome.get("uwagi")):
                    if current.get("fix_limit_hits", 0) == 0:
                        fields.update(node="plan", **deepcopy(PLAN_RESET), fix_rounds=0,
                                      fix_limit_hits=current.get("fix_limit_hits", 0) + 1, result="pending",
                                      reason=f"fix round limit: {FIX_ROUND_LIMIT} Check→Fix rounds")
                    else:
                        fields.update(node="plan", **deepcopy(PLAN_RESET), result="pending", fix_rounds=0,
                                      fix_limit_hits=current.get("fix_limit_hits", 1) + 1,
                                      split_pending=True, split_tasks=None, children=[],
                                      reason="fix round limit reached twice; split")
                    fingerprint = fields.get("progress_diff_fingerprint", current.get("progress_diff_fingerprint"))
                    if current.get("pr") and fingerprint is not None:
                        fields["replan_diff_fingerprint"] = fingerprint
        case Fixed():
            sha = outcome.get("sha") or fields.get("sha")
            rechecks = current.get("dispute_rechecks", [])
            previous_sha = outcome.get('previous_sha', None if outcome.get('result') == 'pushed' else current.get('sha'))
            if sha and sha == previous_sha:
                if sha in rechecks:
                    fields.update(node="plan", **deepcopy(PLAN_RESET))
                else:
                    fields.update(node="check", verdict=None, dispute_rechecks=rechecks + [sha])
            else:
                fields.update(node="check", verdict=None)
        case Closed():
            fields.update(result="closed", waiting_on=None, awaiting=None, retry_at=0,
                          issue_since=None, failures=0, reason=outcome.get("reason"), last_error=None)
            if outcome.get("closed_by"):
                fields["closed_by"] = outcome["closed_by"]
        case Merged():
            fields["result"] = outcome["result"]
        case RedMain():
            fields.update(node=current.get("node") or ("check" if outcome.get("pr") else "plan"),
                          result="running", reason=None, retry_at=0)
            if current.get("awaiting") == "children":
                fields.update(node="plan", awaiting=None, children=[], split_tasks=None,
                              split_generation=current.get("split_generation", 0) + 1)
        case Progress():
            counts = outcome["counts"]
            stalled = (run.diff_hash == outcome["diff_hash"]
                       or (current.get("fix_fingerprint") == outcome["fingerprint"]
                           and current.get("fix_hunk_fingerprint") == outcome["hunk_fingerprint"])
                       or (len(counts) == 3 and min(counts[1:]) >= counts[0]))
            return replace(run, no_progress=stalled)
        case Dispatched() | Updated():
            pass
        case _:
            assert_never(event)
    if fields.get("node") == "merge":
        sha = fields.get("sha", current.get("sha")) or ""
        if not merge_allowed({**current, **fields}, sha):
            fields.update(node="check", verdict=None, result="check")
    if "node" in fields and (fields["node"] != current.get("node") or "node_since" not in current):
        current["node_since"] = event.ts
    if fields.get("last_attempt") and not current.get("issue_since"):
        current["issue_since"] = event.ts
    if fields.get("result") == "merged":
        current["issue_since"] = None
    current.update(fields)
    if fields.get("failures") == 0 and "result" not in fields and current.get("result") == "failed":
        current["result"] = "running"
    return Run(current, current.get("diff_fingerprint"))


def _kind(row: dict, pr: bool = False) -> int:
    if (row.get("title", "").startswith("[docs-audit]")
            or any((label.get("name") if isinstance(label, dict) else label) == "docs"
                   for label in row.get("labels", []))):
        return 1
    if not pr:
        return 0
    files = row.get("files")
    if not files:
        diff = row.get("diff") or ""
        files = [path for pair in re.findall(r"^diff --git a/(.*?) b/(.*?)$", diff, re.MULTILINE)
                 for path in pair]
        files.extend(path.removeprefix("a/").removeprefix("b/")
                     for path in re.findall(r"^(?:---|\+\+\+) ([^\t\n]+)", diff, re.MULTILINE)
                     if path != "/dev/null")
    paths = [file.get("path") or file.get("filename") if isinstance(file, dict) else file
             for file in files]
    return int(change_kind(paths) == "docs")


def superseded(repo: RepoSnapshot, rows) -> dict[int, int]:
    parents = {}
    branches = {pr.get("headRefName") for pr in repo.prs or () if pr.get("state", "OPEN") == "OPEN"}
    for row in rows:
        match = re.search(r"^Lokay parent: #(\d+); split: (\d+); task: \d+$", row.get("body") or "", re.MULTILINE)
        if not match:
            continue
        child = int(row["number"])
        parent, generation = map(int, match.groups())
        saved = repo.states.get(parent, {})
        state = repo.states.get(child, {})
        if (saved.get("split_generation", 0) > generation and child not in saved.get("children", [])
                and state.get("result") != "merged" and not state.get("pr")
                and f"lokay/{child}" not in branches):
            parents[child] = parent
    return parents


def blockers(repo: RepoSnapshot, issue: int) -> dict:
    state = repo.states.get(issue, {})
    body = "\n".join([state.get("issue_body") or "", state.get("remote_body") or "",
                      *(row.get("body") or "" for row in repo.issues or () if row["number"] == issue)])
    numbers = set(state.get("blocked_by") or [])
    for line in re.findall(r"^Lokay after: (#[1-9]\d*(?:, #[1-9]\d*)*)\s*$", body or "", re.MULTILINE):
        numbers.update(int(number) for number in re.findall(r"#(\d+)", line))
    return {number: repo.states.get(number, {}).get("result") for number in sorted(numbers)}


def pick(snapshot: Snapshot) -> Pick | None:
    from lokay.store import derive_waiting_on, last_activity

    snapshot = replace(snapshot, repos=tuple(
        replace(repo, states={issue: {**state, "waiting_on": derive_waiting_on(state, snapshot.now)}
                              for issue, state in repo.states.items()})
        for repo in snapshot.repos))
    snapshot = replace(snapshot, repos=tuple(
        replace(repo, states={issue: {**state, "result": "parked"}
                                 if repo.main_sha is not None
                                 and ((state.get("result") == "empty_patch" and repo.main_sha != state.get("empty_main_sha"))
                                      or (state.get("result") == "same_patch" and repo.main_sha != state.get("same_main_sha")))
                                 else state for issue, state in repo.states.items()})
        for repo in snapshot.repos))
    blocked = {(repo.name, issue) for repo in snapshot.repos for issue in repo.states
               if any(result != "merged" for result in blockers(repo, issue).values())}
    repos = sorted(snapshot.repos, key=lambda row: (row.last_attempt, row.name))
    for repo in repos:
        if repo.busy:
            continue
        number = repo.status.get("issue")
        unhealthy = (repo.status.get("status") == "red"
                     or (repo.status.get("status") == "unknown"
                         and snapshot.now - repo.status.get("since", snapshot.now) >= 3600))
        if (unhealthy and number and (repo.name, number) not in blocked
                and not (repo.status.get("exhausted_sha")
                         and repo.status["exhausted_sha"] == repo.status.get("baseline", {}).get("sha"))):
            state = repo.states.get(number, {})
            children = state.get("children", []) if state.get("waiting_on") == "children" else [number]
            if (state.get("waiting_on") == "children"
                    and all(repo.states.get(child, {}).get("result") in ("failed", "merged", "closed", "empty_patch")
                            for child in children)
                    and (snapshot.only_issue is None or snapshot.only_issue == number)):
                return Pick(repo.name, number, "red_main")
            for child in children:
                child_state = repo.states.get(child, {})
                if ((repo.name, child) not in blocked and child_state.get("waiting_on") != "children"
                        and child_state.get("result") not in ("failed", "merged", "closed", "empty_patch")
                        and (snapshot.only_issue is None or snapshot.only_issue == child)):
                    return Pick(repo.name, child, "red_main")
        for parent, state in repo.states.items():
            if (state.get("waiting_on") == "children"
                    and (snapshot.only_issue is None or snapshot.only_issue == parent)
                    and (repo.name, parent) not in blocked
                    and any(result in ("closed", "failed", "empty_patch") for child in state.get("children", [])
                            for result in blockers(repo, child).values())):
                return Pick(repo.name, parent, "replan")
        due = []
        for issue, state in repo.states.items():
            if ((repo.name, issue) in blocked or state.get("result") in ("merged", "closed", "empty_patch", "same_patch")
                    or state.get("waiting_on") == "children"
                    or (snapshot.only_issue is not None and snapshot.only_issue != issue)):
                continue
            retry_at = state.get("retry_at", 0)
            last_attempt = state.get("last_attempt", 0)
            pending = state.get("result") == "pending" and state.get("node") in ("plan", "build", "check")
            if retry_at > snapshot.now:
                continue
            if pending and last_activity(state) + 300 > snapshot.now and retry_at <= 0:
                continue
            if not (state.get("waiting_on") in ("ci", "retry_at") or retry_at > 0
                    or (pending and last_activity(state) + 300 <= snapshot.now)
                    or (state.get("result") == "failed" and retry_at <= 0
                        and state.get("node") in ("check", "fix", "merge") and state.get("pr")
                        and last_activity(state) + 300 <= snapshot.now)
                    or (state.get("result") == "fix" and state.get("node") == "fix"
                        and state.get("pr") and last_activity(state) + 300 <= snapshot.now)):
                continue
            due.append((retry_at, last_attempt, issue, state))
        if due:
            _, _, issue, state = min(due, key=lambda row: row[:3])
            if state.get("pr"):
                target = {"number": pr_number(state["pr"]), "headRefName": state.get("branch") or f"lokay/{issue}"}
                if state.get("sha"):
                    target["headRefOid"] = state["sha"]
                return Pick(repo.name, issue, "pr", target)
            return Pick(repo.name, issue, "issue", {"number": issue})
        if repo.prs is None:
            return Pick(repo.name, 0, "prs")
        ready = []
        for pr in repo.prs:
            if pr.get("state", "OPEN") != "OPEN":
                continue
            branch = pr["headRefName"]
            if not branch.startswith("lokay/") or not branch[6:].isdecimal():
                continue
            issue = int(branch[6:])
            if snapshot.only_issue is not None and snapshot.only_issue != issue:
                continue
            state = repo.states[issue]
            if (repo.name, issue) in blocked or state.get("result") in ("closed", "merged", "empty_patch", "same_patch"):
                continue
            parked = state.get("result") == "parked"
            if (parked or state.get("waiting_on", "ready" if not state else None) == "ready"):
                ready.append((_kind(pr, pr=True), state.get("last_attempt", 0), pr["number"], issue, pr))
        fallback = None
        if ready:
            _, _, _, issue, target = min(ready, key=lambda row: row[:4])
            fallback = Pick(repo.name, issue, "pr", target)
            pr_latest = max((state.get("last_attempt", 0) for state in repo.states.values()
                             if state.get("pr")), default=0)
            issue_latest = max((state.get("last_attempt", 0) for state in repo.states.values()
                                if not state.get("pr")), default=0)
            if pr_latest <= issue_latest:
                return fallback
        if repo.issues is None:
            return Pick(repo.name, 0, "issues")
        for issue in sorted(repo.issues, key=lambda row: (_kind(row), row.get("createdAt") or "", row["number"])):
            number = issue["number"]
            if ((repo.name, number) not in blocked and issue.get("state", "OPEN") == "OPEN"
                    and (snapshot.only_issue is None or snapshot.only_issue == number)
                    and repo.states[number].get("result") not in ("merged", "closed", "empty_patch", "same_patch")
                    and (repo.states[number].get("result") == "parked"
                         or repo.states[number].get("waiting_on", "ready" if not repo.states[number] else None) == "ready")
                    and number not in repo.open_prs):
                return Pick(repo.name, number, "issue", issue)
        if fallback is not None:
            return fallback
    return None
