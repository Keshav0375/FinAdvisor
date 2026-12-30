"""Strict one-epic flow for GitHub Project #7.

One epic is In progress at a time, in ORDER. The "Ticket board" view shows only that epic's tickets.
When every sub-issue of the active epic is closed, the epic is set to Closed (the project's
auto-close workflow then closes the issue) and the next epic in ORDER becomes In progress.
One ticket is In progress at a time. When there is none, the first Ready ticket of the active epic
starts. The queue is the sub-issue order on the epic issue: drag sub-issues there to change it.
Items with no Status get Ready (closed issues get Closed). Safe to run again at any time.
An empty "Ticket type" of a ticket (not an epic) is set from its label spike, bug or story (none: Story).
Needs GH_TOKEN with the project and repo scopes.
"""
import json
import os
import re
import subprocess
import sys

OWNER, REPO, PROJECT = "Keshav0375", "FinAdvisor", "PVT_kwHOBTMg2M4BqpYO"
TICKET_VIEW = "Ticket board"
# Epic issue numbers in work order.
ORDER = [1, 356, 355, 361, 357, 358, 359, 354, 360, 525]  # E0 to E9


def gql(query, **variables):
    args = ["gh", "api", "graphql", "-f", f"query={query}"]
    for k, v in variables.items():
        args += ["-F" if isinstance(v, int) else "-f", f"{k}={v}"]
    r = subprocess.run(args, capture_output=True, text=True)
    data = json.loads(r.stdout or "{}")
    if r.returncode or data.get("errors"):
        sys.exit(f"graphql failed: {r.stdout} {r.stderr}")
    return data["data"]


def load():
    meta = gql('query($p:ID!){node(id:$p){... on ProjectV2{field(name:"Status"){... on ProjectV2SingleSelectField{id options{id name}}}'
               ' types: field(name:"Ticket type"){... on ProjectV2SingleSelectField{id options{id name}}}'
               ' views(first:50){nodes{id name}}}}}', p=PROJECT)["node"]
    items, cursor = [], None
    while True:
        page = gql('query($p:ID!,$c:String){node(id:$p){... on ProjectV2{items(first:100,after:$c){pageInfo{hasNextPage endCursor}'
                   ' nodes{id content{... on Issue{number title state parent{number} labels(first:20){nodes{name}}}}'
                   ' fieldValueByName(name:"Status"){... on ProjectV2ItemFieldSingleSelectValue{name}}'
                   ' type: fieldValueByName(name:"Ticket type"){... on ProjectV2ItemFieldSingleSelectValue{name}}}}}}}',
                   p=PROJECT, **({"c": cursor} if cursor else {}))["node"]["items"]
        items += [i for i in page["nodes"] if i["content"]]
        if not page["pageInfo"]["hasNextPage"]:
            break
        cursor = page["pageInfo"]["endCursor"]
    return meta, items


ISSUE_REF = re.compile(r"(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?|refs?)\s+#(\d+)", re.I)
# Ticket key as in the issue titles: "[Fin-E16T03] ...". PR titles must start with it (pr-ticket.yml).
TICKET_KEY = re.compile(r"\bFin-E\d+T\d{2}\b")


def pr_targets(key_to_num):
    """Ticket status a pull_request event asks for, as {issue number: status}.

    PRs into a non-default branch (master) neither link nor close issues, so the
    script moves them: PR opened -> In progress, PR merged -> Dev complete.
    """
    path = os.environ.get("GITHUB_EVENT_PATH")
    if os.environ.get("GITHUB_EVENT_NAME") != "pull_request" or not path:
        return {}
    pr = json.load(open(path))["pull_request"]
    if pr["state"] == "closed" and not pr.get("merged"):
        return {}
    want = "Dev complete" if pr.get("merged") else "In progress"
    nums = {int(n) for n in ISSUE_REF.findall(f'{pr["title"]}\n{pr.get("body") or ""}')}
    nums |= {key_to_num[k] for k in TICKET_KEY.findall(pr["title"]) if k in key_to_num}
    return {n: want for n in nums}


def ticket_moves(tickets, queue, started=None):
    """Status changes that leave exactly one ticket In progress, as {issue number: status}.

    tickets: {number: (is_open, status)}. queue: the active epic's tickets in work order.
    started: the ticket whose PR was just opened; it wins over a ticket that this script started.
    """
    moves = {n: "Closed" for n, (is_open, s) in tickets.items() if not is_open and s == "In progress"}
    working = [n for n, (is_open, s) in tickets.items() if is_open and s == "In progress"]
    if working:
        rank = {n: i for i, n in enumerate(queue)}
        keep = started if started in working else min(working, key=lambda n: (rank.get(n, len(rank)), n))
        moves.update({n: "Ready" for n in working if n != keep})
        return moves
    first = next((n for n in queue if tickets.get(n) == (True, "Ready")), None)
    if first is not None:
        moves[first] = "In progress"
    return moves


def ticket_type(num, labels, current):
    """`Ticket type` to write, or None: epics get none and a set value stays."""
    if num in ORDER or current:
        return None
    return next((t for t in ("Spike", "Bug", "Story") if t.lower() in labels), "Story")


def set_option(item_id, field_id, option_id):
    gql('mutation($p:ID!,$i:ID!,$f:ID!,$o:String!){updateProjectV2ItemFieldValue(input:{projectId:$p,itemId:$i,fieldId:$f,'
        'value:{singleSelectOptionId:$o}}){projectV2Item{id}}}', p=PROJECT, i=item_id, f=field_id, o=option_id)


RANK = ["Ready", "In progress", "Dev complete", "In review", "Closed"]


def main():
    meta, items = load()
    field = meta["field"]["id"]
    opt = {o["name"]: o["id"] for o in meta["field"]["options"]}
    by_num = {i["content"]["number"]: i for i in items}
    status = {n: (i["fieldValueByName"] or {}).get("name") for n, i in by_num.items()}

    def set_status(num, name):
        if status.get(num) == name:
            return
        set_option(by_num[num]["id"], field, opt[name])
        print(f"#{num}: {status.get(num)} -> {name}")
        status[num] = name

    for num, item in by_num.items():
        if status[num] is None:
            set_status(num, "Closed" if item["content"]["state"] == "CLOSED" else "Ready")

    keys = {}
    for num, item in by_num.items():
        m = re.match(r"\[(Fin-E\d+T\d{2})\]", item["content"]["title"])
        if m:
            keys[m.group(1)] = num
    started = None
    for num, want in pr_targets(keys).items():
        # never move a ticket backwards (a late "opened" event must not undo Dev complete)
        if num in by_num and RANK.index(want) > RANK.index(status[num] or "Ready"):
            set_status(num, want)
            if want == "In progress":
                started = num

    def epic_done(epic):
        kids = [i for i in items if (i["content"]["parent"] or {}).get("number") == epic]
        return bool(kids) and all(k["content"]["state"] == "CLOSED" for k in kids)

    active = None
    for epic in ORDER:
        if epic_done(epic):
            set_status(epic, "Closed")
        elif active is None:
            active = epic
            set_status(epic, "In progress")
        elif status[epic] == "In progress":
            set_status(epic, "Ready")

    queue = []
    if active:
        epic_issue = gql('query($o:String!,$r:String!,$n:Int!){repository(owner:$o,name:$r){issue(number:$n){'
                         'subIssues(first:100){nodes{number}}}}}', o=OWNER, r=REPO, n=active)["repository"]["issue"]
        queue = [k["number"] for k in epic_issue["subIssues"]["nodes"]]
    tickets = {n: (i["content"]["state"] == "OPEN", status[n]) for n, i in by_num.items() if n not in ORDER}
    for num, name in ticket_moves(tickets, queue, started).items():
        set_status(num, name)

    view = next((v["id"] for v in meta["views"]["nodes"] if v["name"] == TICKET_VIEW), None)
    flt = f'level:Task parent-issue:"{OWNER}/{REPO}#{active}"' if active else "level:Task"
    if view:
        gql('mutation($v:ID!,$f:String!){updateProjectV2View(input:{viewId:$v,filter:$f}){projectV2View{id}}}', v=view, f=flt)
    print(f"active epic: #{active}; {TICKET_VIEW} filter: {flt}")

    types = meta["types"] or {}
    type_opt = {o["name"]: o["id"] for o in types.get("options", [])}
    for num, item in by_num.items():
        labels = {lab["name"] for lab in item["content"]["labels"]["nodes"]}
        want = ticket_type(num, labels, (item["type"] or {}).get("name"))
        if not want:
            continue
        if want not in type_opt:
            print(f"#{num}: no Ticket type option {want}, skipped")
            continue
        set_option(item["id"], types["id"], type_opt[want])
        print(f"#{num}: Ticket type -> {want}")


if __name__ == "__main__":
    main()
