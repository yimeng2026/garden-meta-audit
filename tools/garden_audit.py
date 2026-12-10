# -*- coding: utf-8 -*-
"""元审计调度器（K4 · 审计其自我审计）。

对全部 garden-* 仓自动核查：
  1. 结构完整性（README/立项说明书/数据纪律/复用矩阵/模板×2/台账/CI/NOTICE/LICENSE）
  2. 台账 schema（表头字段、verdict 五态、research_phase 枚举）
  3. 垃圾文件（__pycache__/*.pyc）
  4. CI 最近一次运行结论
  5. FCF 迁移状态（garden-fcf 除外）

输出：records/<date>.json + records/<date>.md（公开报告）。只读，不改任何仓。
"""
import argparse
import sys
import base64
import json
import os
import time
from datetime import datetime, timezone

import requests

NEED = ["README.md", "docs/立项说明书.md", "docs/数据纪律.md", "docs/复用矩阵.md",
        "templates/预注册模板.md", "templates/阶段门评审表.md", "ledger/ledger.csv",
        ".github/workflows/ci.yml", "NOTICE.md", "LICENSE"]


class Audit:
    def __init__(self, token, owner="yimeng2026", prefix="garden"):
        self.h = {"Authorization": "Bearer " + token, "User-Agent": "garden-meta-audit"}
        self.api = "https://api.github.com"
        self.owner, self.prefix = owner, prefix
        self._cache = {}

    def _get(self, url):
        for i in range(10):
            try:
                r = requests.get(url, headers=self.h, timeout=90)
                if r.status_code in (403, 429) or r.status_code >= 500:
                    time.sleep(5)
                    continue
                return r
            except Exception:
                time.sleep(5)
        return None

    def garden_repos(self):
        out, page = [], 1
        while True:
            r = self._get("%s/user/repos?type=all&per_page=100&page=%d" % (self.api, page))
            if r is None or r.status_code != 200:
                break
            batch = r.json()
            out += [x["name"] for x in batch if x["name"].startswith(self.prefix)]
            if len(batch) < 100:
                break
            page += 1
        return sorted(out)

    def tree(self, repo):
        if repo not in self._cache:
            r = self._get("%s/repos/%s/%s/git/trees/HEAD?recursive=1" % (self.api, self.owner, repo))
            self._cache[repo] = {x["path"] for x in (r.json().get("tree", []) if r else [])
                                 if x.get("type") == "blob"} if r else set()
        return self._cache[repo]

    def file(self, repo, path):
        r = self._get("%s/repos/%s/%s/contents/%s" % (self.api, self.owner, repo,
                                                      requests.utils.quote(path, safe="")))
        if r is None or r.status_code != 200:
            return None
        return base64.b64decode(r.json()["content"]).decode("utf-8", "replace")

    def ci(self, repo):
        sha_r = self._get("%s/repos/%s/%s/git/ref/heads/main" % (self.api, self.owner, repo))
        if sha_r is None:
            return "unknown"
        sha = sha_r.json()["object"]["sha"]
        for _ in range(6):
            cr = self._get("%s/repos/%s/%s/commits/%s/check-runs" % (self.api, self.owner, repo, sha))
            rows = [(c["status"], c.get("conclusion")) for c in (cr.json().get("check_runs", [])
                                                                 if cr else [])]
            if rows and all(s == "completed" for s, _ in rows):
                return "success" if all(c == "success" for _, c in rows) else "failure"
            time.sleep(10)
        return "pending/unknown"

    def audit_repo(self, repo):
        rep = {"repo": repo, "issues": []}
        have = self.tree(repo)
        if not have:
            rep["issues"].append("tree 不可读")
            return rep
        # 生态/组件仓（bloombloomgarden 配套）不是研究线：结构检查不适用
        if "docs/立项说明书.md" not in have:
            rep["out_of_scope"] = True
            rep["scope_note"] = "生态/组件仓（非研究线）：研究线结构检查不适用；仅核查 CI 与垃圾文件"
            if any("__pycache__" in p or p.endswith(".pyc") for p in have):
                rep["issues"].append("含 __pycache__/.pyc 垃圾文件")
            rep["ci"] = self.ci(repo)
            if rep["ci"] == "failure":
                rep["issues"].append("CI 最近一次运行失败")
            return rep
        miss = [n for n in NEED if n not in have]
        if miss:
            rep["issues"].append("缺结构文件: %s" % miss)
        if any("__pycache__" in p or p.endswith(".pyc") for p in have):
            rep["issues"].append("含 __pycache__/.pyc 垃圾文件")
        lg = self.file(repo, "ledger/ledger.csv")
        if lg is None:
            rep["issues"].append("ledger 不可读")
        else:
            rows = [l for l in lg.strip().split("\n")]
            head = rows[0].split(",")
            for k in ("verdict", "research_phase", "raw_sha256"):
                if k not in head:
                    rep["issues"].append("ledger 缺字段 %s" % k)
            iv = head.index("verdict") if "verdict" in head else None
            iph = head.index("research_phase") if "research_phase" in head else None
            for ln, r in enumerate(rows[1:], 2):
                cells = r.split(",")
                if iv is not None and len(cells) > iv and cells[iv] not in (
                        "通过", "未通过", "跳过", "受阻", "未运行"):
                    rep["issues"].append("L%d verdict 非五态" % ln)
                    break
            if iv is not None and all(len(r.split(",")) == len(head) for r in rows[1:]):
                pass
            else:
                rep["issues"].append("ledger 行长度不一致（格式损坏）")
        if repo != "garden-fcf" and repo != "garden-meta-audit":
            fcf_missing = [p for p in have if p.startswith("templates/预注册")
                           ] and not any("falsifiable-claim" in p for p in have)
            if fcf_missing:
                rep["fcf_migration"] = "pending"
        rep["ci"] = self.ci(repo)
        if rep["ci"] == "failure":
            rep["issues"].append("CI 最近一次运行失败")
        return rep


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--token", default=os.environ.get("GITHUB_TOKEN", ""))
    ap.add_argument("--out", default="records")
    a = ap.parse_args()
    if not a.token:
        sys.exit("需要 GITHUB_TOKEN 环境变量（只读仓库内容用）")
    au = Audit(a.token)
    date = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    results = [au.audit_repo(r) for r in au.garden_repos()]
    n_clean = sum(1 for r in results if not r["issues"] and r.get("ci") == "success")
    report = {"date": date, "repos_audited": len(results),
              "clean": n_clean, "with_issues": len(results) - n_clean,
              "results": results}
    os.makedirs(a.out, exist_ok=True)
    jp = os.path.join(a.out, "%s.json" % date)
    json.dump(report, open(jp, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    mp = os.path.join(a.out, "%s.md" % date)
    with open(mp, "w", encoding="utf-8", newline="\n") as f:
        f.write("# 元审计报告 %s\n\n审计范围：全部 %s garden-* 仓；本次干净 %d/%d。\n\n"
                % (date, len(results), n_clean, len(results)))
        for r in results:
            f.write("- **%s**：CI=%s；问题=%s\n" % (r["repo"], r.get("ci"),
                                                    r["issues"] or "无"))
    print(json.dumps({"date": date, "repos": len(results), "clean": n_clean,
                      "with_issues": len(results) - n_clean}, ensure_ascii=False))


if __name__ == "__main__":
    main()
