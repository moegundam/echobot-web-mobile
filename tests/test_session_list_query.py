import subprocess
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def test_admin_session_query_clamps_and_omits_empty_filters():
    script = r'''
import { adminSessionQuery } from "./echobot/app/web/features/sessions/list.js";

const first = adminSessionQuery({ query: "  support  ", mode: "agent", page: 0 });
if (first.toString() !== "q=support&mode=force_agent&page=1&page_size=50") throw new Error(first);
const empty = adminSessionQuery({ query: " ", mode: "", page: 4, pageSize: 50 });
if (empty.toString() !== "page=4&page_size=50") throw new Error(empty);
'''
    subprocess.run(
        ["node", "--input-type=module", "-e", script],
        cwd=ROOT,
        check=True,
        timeout=10,
    )
