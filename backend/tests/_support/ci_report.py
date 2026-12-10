"""Riepilogo in italiano dei test CI (da junit xml) in Markdown: passati, falliti, saltati per motivo."""
import collections
import re
import sys
import xml.etree.ElementTree as ET

LABELS = {
    "preview_data": "Servono i dati del preview (in CI il database è vuoto)",
    "external": "Servono servizi o binari esterni reali",
    "slow": "Prove di prestazioni, si lanciano a mano",
    "legacy": "Test vecchi da riscrivere (saltati ovunque)",
    "altro": "Saltati dal test stesso (condizione non presente)",
}


def build(path: str) -> str:
    tot = collections.Counter()
    skipped = collections.defaultdict(lambda: collections.Counter())
    reasons = {}
    failed = []
    for tc in ET.parse(path).iter("testcase"):
        mod = (tc.get("classname") or "").split(".")
        fname = next((p for p in mod if p.startswith("test")), mod[-1]) + ".py"
        if tc.find("failure") is not None or tc.find("error") is not None:
            tot["falliti"] += 1
            e = tc.find("failure") if tc.find("failure") is not None else tc.find("error")
            failed.append(f"{fname} › {tc.get('name')}: {(e.get('message') or '').splitlines()[0][:140] if e.get('message') else ''}")
        elif tc.find("skipped") is not None:
            tot["saltati"] += 1
            msg = tc.find("skipped").get("message") or ""
            m = re.match(r"\[(\w+)\]\s*(.*)", msg)
            cat, why = (m.group(1), m.group(2)) if m else ("altro", msg)
            skipped[cat][fname] += 1
            reasons.setdefault((cat, fname), why[:160])
        else:
            tot["passati"] += 1
    ok = tot["falliti"] == 0
    out = [f"## {'✅' if ok else '❌'} Test backend: {tot['passati']} passati · {tot['falliti']} falliti · {tot['saltati']} saltati", ""]
    if failed:
        out += ["### Falliti", ""] + [f"- {f}" for f in failed[:50]] + [""]
    if skipped:
        out += ["### Saltati, per motivo", "", "| Motivo | Test | File |", "|---|---:|---:|"]
        for cat, files in sorted(skipped.items(), key=lambda x: -sum(x[1].values())):
            out.append(f"| {LABELS.get(cat, cat)} | {sum(files.values())} | {len(files)} |")
        out.append("")
        for cat, files in sorted(skipped.items(), key=lambda x: -sum(x[1].values())):
            out += [f"<details><summary>{LABELS.get(cat, cat)} – {len(files)} file</summary>", ""]
            out += [f"- `{f}` ({n}): {reasons[(cat, f)]}" for f, n in files.most_common()]
            out += ["", "</details>", ""]
    return "\n".join(out)


if __name__ == "__main__":
    print(build(sys.argv[1]))
