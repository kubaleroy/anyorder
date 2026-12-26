"""Write src/logic/topics.ts from anyorder.explain, so that hovers and `anyorder explain` agree."""

import json
import sys
from dataclasses import asdict
from pathlib import Path

here = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(here.parent.parent / "src"))

from anyorder.explain import TOPICS  # noqa: E402

target = here / "src" / "logic" / "topics.ts"
data = json.dumps({k: asdict(t) for k, t in TOPICS.items()}, indent=2, ensure_ascii=False)
text = (
    "// Generated from src/anyorder/explain.py by scripts/topics.py. Do not edit.\n"
    'import type { Topic } from "./explain";\n\n'
    f"export const TOPICS: Record<string, Topic> = {data};\n"
)
if "--check" in sys.argv:
    sys.exit(0 if target.read_text(encoding="utf-8") == text else "topics.ts is out of date: npm run topics")
target.write_text(text, encoding="utf-8", newline="\n")
