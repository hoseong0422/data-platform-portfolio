"""복사 버튼이 달린 코드 박스 HTML 빌더.

prefab-ui 의 `Code` 컴포넌트는 텍스트 선택이 불가하고 복사 버튼이 없다.
Claude Desktop 의 MCP Apps 호스트가 prefab-ui 의 `CallTool`/`SendMessage`
action 을 dispatch 하지 않아 인터랙티브 버튼도 무동작이다. 차선책으로
Embed iframe 안에 자체 코드 박스 + JS 복사 버튼을 넣는다.
"""
from __future__ import annotations

import html
import json


def build_copy_box_html(command: str, height: int = 110) -> str:
    """복사 버튼이 있는 명령어 박스 HTML 반환.

    Args:
        command: 코드 박스에 표시 + 복사할 명령어 텍스트.
        height: iframe 높이 px (Embed 의 height 와 맞춰서).
    """
    cmd_text = html.escape(command, quote=False)
    cmd_json = json.dumps(command, ensure_ascii=False)

    return f"""<!DOCTYPE html>
<html>
<head>
<meta charset="utf-8">
<style>
  * {{ box-sizing: border-box; }}
  html, body {{
    margin: 0; padding: 0;
    font-family: ui-monospace, "SF Mono", Menlo, monospace;
    background: transparent;
  }}
  .box {{
    display: flex; align-items: center;
    gap: 8px;
    padding: 10px 12px;
    background: #f1f5f9;
    border: 1px solid #e2e8f0;
    border-radius: 8px;
    min-height: {height - 20}px;
  }}
  pre {{
    flex: 1; margin: 0; padding: 0;
    font-size: 12px; line-height: 1.5; color: #0f172a;
    white-space: pre-wrap; word-break: break-all;
    user-select: text; -webkit-user-select: text;
  }}
  button {{
    flex: 0 0 auto;
    padding: 6px 14px;
    border: 1px solid #3b82f6; background: #3b82f6; color: #fff;
    border-radius: 6px; cursor: pointer;
    font-size: 12px; font-weight: 600;
    font-family: inherit;
    transition: background 0.15s, border-color 0.15s;
    white-space: nowrap;
  }}
  button:hover {{ background: #2563eb; border-color: #2563eb; }}
  button.copied {{ background: #10b981; border-color: #047857; }}
  .hint {{
    margin-top: 6px; padding: 0 4px;
    font-size: 11px; color: #64748b;
    font-family: -apple-system, "Pretendard", sans-serif;
  }}
</style>
</head>
<body>
  <div class="box">
    <pre id="cmd">{cmd_text}</pre>
    <button id="btn" type="button">복사</button>
  </div>
  <div class="hint">위 명령어를 채팅창에 붙여넣고 &lt;복사한_asset_id&gt; 자리에 노드 Tab 의 asset_id 를 넣으세요.</div>

<script>
(function() {{
  var btn = document.getElementById('btn');
  var cmd = {cmd_json};

  function fallbackCopy(text) {{
    var ta = document.createElement('textarea');
    ta.value = text;
    ta.style.position = 'fixed'; ta.style.opacity = '0';
    document.body.appendChild(ta);
    ta.select();
    try {{ document.execCommand('copy'); return true; }}
    catch (e) {{ return false; }}
    finally {{ document.body.removeChild(ta); }}
  }}

  function showCopied() {{
    var prev = btn.textContent;
    btn.textContent = '복사됨 ✓';
    btn.classList.add('copied');
    setTimeout(function() {{
      btn.textContent = prev;
      btn.classList.remove('copied');
    }}, 1500);
  }}

  btn.addEventListener('click', function() {{
    if (navigator.clipboard && navigator.clipboard.writeText) {{
      navigator.clipboard.writeText(cmd).then(showCopied, function() {{
        if (fallbackCopy(cmd)) showCopied();
      }});
    }} else if (fallbackCopy(cmd)) {{
      showCopied();
    }}
  }});
}})();
</script>
</body>
</html>
"""
