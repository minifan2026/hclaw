"""打包入口。

PyInstaller 会把这里当作顶层脚本执行，相对导入（`from .cli import main`）会失效，
所以必须用绝对导入；另外双击（无参数）时默认落到 `serve`，否则用户只会看到一段帮助文本。
"""

import sys

from hclaw.cli import main

if len(sys.argv) == 1:
    sys.argv.append("serve")

raise SystemExit(main())
