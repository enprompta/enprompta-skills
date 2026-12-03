#!/usr/bin/env python3
"""Live adapter: runs the real worldcup2026 agent for one trial.

Mirrors worldcup.ask() (same model, system prompt, tools and loop cap) but
records what the evaluator needs instead of streaming to a terminal: every tool
call and tool result as a transcript, the answer text with its web sources
appended (the CLI prints those to the user too), and token usage.

Needs a checkout of https://github.com/enprompta/worldcup2026 and the
`anthropic` package installed from its requirements.txt:

    export WORLDCUP_DIR=/path/to/worldcup2026
    export ANTHROPIC_API_KEY=...            # your key; every trial is billed to it
    python scripts/agent_eval.py run --cases examples/worldcup/cases.jsonl \
        --agent "python examples/worldcup/live_agent.py" --k 3 --sandbox \
        --budget examples/worldcup/budget.json --prices prices.json

The agent only reads (sample data and web search), so --sandbox is accurate.
"""
import json
import os
import sys
import time

sys.path.insert(0, os.environ.get("WORLDCUP_DIR", "."))
try:
    import anthropic  # noqa: E402
    import worldcup  # noqa: E402
    from worldcup_tools import run_tool_uses  # noqa: E402
except ImportError as exc:  # pragma: no cover - depends on the user's checkout
    print(f"set WORLDCUP_DIR to a worldcup2026 checkout and install its requirements ({exc})", file=sys.stderr)
    sys.exit(2)


def block_dict(block):
    return block.model_dump() if hasattr(block, "model_dump") else dict(block)


def main():
    req = json.load(sys.stdin)
    question = req["case"]["input"]
    client = anthropic.Anthropic()
    messages = [{"role": "user", "content": question}]
    steps = [{"role": "user", "content": question}]
    answer, citations = [], []
    usage = {"model": worldcup.MODEL, "input_tokens": 0, "output_tokens": 0}
    started = time.monotonic()

    for _ in range(8):  # same cap as worldcup.ask()
        final = client.messages.create(
            model=worldcup.MODEL, max_tokens=4096, system=worldcup.SYSTEM_PROMPT,
            tools=worldcup.ALL_TOOLS, messages=messages,
        )
        usage["input_tokens"] += final.usage.input_tokens
        usage["output_tokens"] += final.usage.output_tokens
        messages.append({"role": "assistant", "content": final.content})
        citations += worldcup.extract_citations(final.content)
        for block in final.content:
            b = block_dict(block)
            if b.get("type") == "text" and b.get("text"):
                answer.append(b["text"])
                steps.append({"role": "assistant", "content": b["text"]})
            elif b.get("type") in ("tool_use", "server_tool_use"):
                steps.append({"role": "assistant", "toolCall": {"name": b.get("name"), "args": b.get("input") or {}}})
            elif b.get("type") == "web_search_tool_result":
                content = b.get("content")
                urls = [r.get("url") for r in content if isinstance(r, dict)] if isinstance(content, list) else content
                steps.append({"role": "tool", "toolResult": {"urls": urls}})
        if final.stop_reason == "pause_turn":
            messages.append({"role": "user", "content": "Please continue."})
            continue
        if final.stop_reason == "tool_use":
            results = run_tool_uses(final.content)
            for r in results:
                step = {"role": "tool", "toolResult": _maybe_json(r["content"])}
                if r.get("is_error"):
                    step["isError"] = True
                steps.append(step)
            if results:
                messages.append({"role": "user", "content": results})
                continue
        break

    output = "".join(answer)
    urls = list(dict.fromkeys(c["url"] for c in citations))
    if urls:
        output += "\n\nSources:\n" + "\n".join(urls)
    print(json.dumps({
        "output": output,
        "transcript": {"steps": steps},
        "usage": usage,
        "latency_ms": round((time.monotonic() - started) * 1000),
    }, default=str))


def _maybe_json(text):
    try:
        return json.loads(text)
    except (TypeError, ValueError):
        return text


if __name__ == "__main__":
    main()
