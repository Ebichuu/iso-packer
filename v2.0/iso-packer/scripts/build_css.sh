#!/bin/sh
# 从模板和 static/js 里用到的样式类生成 static/css/app.css（页面不再从外网加载 Tailwind）。
# 用法：在 v2.0/iso-packer 目录运行 sh scripts/build_css.sh [输出文件]；需要 Node.js。
set -e
version=${TAILWIND_VERSION:-4.3.5}
npm install --no-save --no-package-lock --no-audit --no-fund "tailwindcss@$version" "@tailwindcss/cli@$version" >/dev/null
./node_modules/.bin/tailwindcss -i static/css/tailwind.input.css -o "${1:-static/css/app.css}" --minify
