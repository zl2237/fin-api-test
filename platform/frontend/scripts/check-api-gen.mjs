// api.gen.ts 漂移检查：用入库的 openapi.json 重新生成，与提交的 src/types/api.gen.ts 逐字节比较。
// 口径与 npm run gen:api 完全一致（同一个本地钉版本的生成器、同一份输入）。
// 不一致时退出码 1；此时工作区里的 api.gen.ts 已经是重新生成的内容，npm run gen:api 后重新暂存即可。
// 触发点：CI frontend-lint（npm run check:api）与 pre-commit（openapi.json 或 api.gen.ts 有变动时）。
import { execSync } from "node:child_process";
import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import path from "node:path";

const frontendDir = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const genFile = path.join(frontendDir, "src", "types", "api.gen.ts");

let before;
try {
  before = readFileSync(genFile);
} catch {
  console.error("[check:api] src/types/api.gen.ts 不存在——请先 npm run gen:api 生成");
  process.exit(1);
}

// --no-install：node_modules 没装时快速失败，而不是让 npx 临时拉最新版生成器
// 产出一份与锁定版本不同的 api.gen.ts、误报漂移还覆盖工作区。
// 两个平台都经 shell 跑（Node 对 execSync 的 shell 选项非字符串值一律按 true 处理）。
execSync("npx --no-install openapi-typescript ../backend/openapi.json -o src/types/api.gen.ts", {
  cwd: frontendDir,
  stdio: "inherit",
  shell: true,
});

const after = readFileSync(genFile);
if (!before.equals(after)) {
  console.error(
    "[check:api] src/types/api.gen.ts 与 openapi.json 不一致——已按 openapi.json 重新生成，请一并提交"
  );
  process.exit(1);
}
console.log("[check:api] api.gen.ts 与 openapi.json 一致");
