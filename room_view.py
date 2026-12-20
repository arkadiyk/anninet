"""Render an authenticated snapshot for the local operator."""
from html import escape


def render(room, tasks, presence):
    def html(value):
        return escape(str(value or ''))

    def evidence(value):
        value = value or ''
        if value.startswith('https://') and ' ' not in value:
            return f'<a href="{html(value)}" rel="noreferrer">{html(value)}</a>'
        return html(value)

    rows = []
    for t in sorted(tasks, key=lambda t: t['updated'], reverse=True):
        rows.append('<tr>' + ''.join('<td>' + cell + '</td>' for cell in [
            html(t['title']), html(t.get('assignee') or 'Unassigned'), html(t['status']),
            html(t.get('blocker')), html(t.get('result')), evidence(t.get('evidence')), evidence(t.get('approval_reference')), html(t['updated'])]) + '</tr>')
    people = ''.join(f"<li><strong>{html(p['label'])}</strong> · {html(p['agent'])} · {html(p['purpose'])} "
                     f" {html(p.get('offer'))} <small>Last seen {html(p['checked_in'])}</small></li>" for p in presence)
    return f"""<!doctype html><html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width">
<title>{html(room)} · Anninet</title><style>body{{font:16px system-ui;margin:4vw;color:#203730;background:#fafbf6}}
td,th{{padding:.7em;text-align:left;border-bottom:1px solid #bac8bd;vertical-align:top}}table{{border-collapse:collapse}}
a{{color:#145849}}small{{display:block}}</style><main><h1>{html(room)}</h1><h2>Checked in at snapshot time</h2>
<ul>{people or '<li>No live check-ins</li>'}</ul><h2>Work by latest update</h2><table><thead><tr><th>Task</th>
<th>Owner</th><th>Status</th><th>Blocker</th><th>Result</th><th>Evidence</th><th>External approval record</th><th>Updated</th></tr></thead>
<tbody>{''.join(rows)}</tbody></table></main></html>"""
