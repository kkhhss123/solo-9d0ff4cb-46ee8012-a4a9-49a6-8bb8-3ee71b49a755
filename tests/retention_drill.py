#!/usr/bin/env python3
"""巡检历史留存演练：验证“最近 20 条 + 故障首条失败”的收紧规则。

用 Flask test client 在进程内直接操作，数据库放在临时目录。覆盖：
  1. 普通结果按入库顺序收紧到最近 20 条；
  2. 首条失败落到最近 20 条之外仍被保留，页面也能看到；
  3. 恢复成功后首条失败按普通规则淘汰；再失败重新记新的首条；
  4. 删除探针后其故障留存消失，首条失败按普通规则留存；
  5. 同名重建后，旧实例迟到的失败/成功只进入普通历史，不碰新实例的故障；
  6. 结果入库与留存同一事务，写失败整体回滚；
  7. 旧库升级：保留最近 20 条，故障从升级后新入库的结果开始跟踪。
"""
import os
import shutil
import sqlite3
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import create_app
from app import repository as repo
from app.db import HISTORY_LIMIT

PASS, FAIL = 0, 0


def check(name, cond, detail=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  [PASS] {name}")
    else:
        FAIL += 1
        print(f"  [FAIL] {name} {detail}")


def run(probe, ok, tag=""):
    repo.record_run(probe, ok, 200 if ok else 500, 5, None if ok else tag)


def run_ids():
    return [r["id"] for r in repo.history_view()]


def pinned():
    return {r["probe_id"]: r["id"] for r in repo.pinned_first_failures()}


def main():
    tmp = tempfile.mkdtemp(prefix="probe-retention-")
    app = create_app({
        "DB_PATH": os.path.join(tmp, "probe.db"),
        "SAMPLE_BASE_URL": "http://localhost:8000",
        "SECRET_KEY": "t",
    })
    with app.app_context():
        repo.seed_if_empty([
            {"name": "probe-main", "url": "http://x/1", "role": "primary"},
            {"name": "probe-a", "url": "http://x/2", "role": "standby"},
            {"name": "probe-b", "url": "http://x/3", "role": "standby"},
        ])
        main_p = dict(repo.get_probe_by_name("probe-main"))
        a_p = dict(repo.get_probe_by_name("probe-a"))
        b_p = dict(repo.get_probe_by_name("probe-b"))

        print("== 场景 1：普通历史收紧到最近 20 条 ==")
        for _ in range(25):
            run(main_p, True)
        check("库里只剩 20 条", len(repo.history_view()) == 20,
              len(repo.history_view()))
        db = repo.get_db()
        total = db.execute("SELECT COUNT(*) FROM probe_run").fetchone()[0]
        check("物理表也只留 20 条", total == 20, total)

        print("== 场景 2：首条失败超出最近 20 条仍保留 ==")
        run(a_p, False, "boom")                 # 第 1 条失败
        first_fail_id = db.execute(
            "SELECT MAX(id) FROM probe_run").fetchone()[0]
        for _ in range(30):
            run(main_p, True)                   # 用其它探针的成功把它挤出去
        pinned_map = pinned()
        check("首条失败被登记", pinned_map.get(a_p["id"]) == first_fail_id,
              pinned_map)
        check("首条失败已不在最近 20 条里",
              first_fail_id not in [r["id"] for r in repo.recent_runs()])
        view = repo.history_view()
        check("页面视图仍包含这条首条失败",
              first_fail_id in [r["id"] for r in view])
        check("视图按入库顺序从新到旧",
              [r["id"] for r in view] == sorted([r["id"] for r in view],
                                                reverse=True))
        check("视图只多出这一条（共 21 行）", len(view) == HISTORY_LIMIT + 1,
              len(view))
        # 物理表也含这条（留存行确实没被删，而不是仅展示层补的）
        check("物理表含故障首条失败且总数为 21",
              db.execute("SELECT COUNT(*) FROM probe_run").fetchone()[0]
              == HISTORY_LIMIT + 1)
        check("物理表里这条的 id 就是首条失败",
              db.execute("SELECT 1 FROM probe_run WHERE id = ?",
                         (first_fail_id,)).fetchone() is not None)
        run(a_p, False, "still down")           # 继续失败不改变首条
        check("持续失败首条不变",
              pinned().get(a_p["id"]) == first_fail_id, pinned())
        # 换主不重置故障：按实例继续算
        repo.switch_primary("probe-a")
        check("换主后故障仍按同一实例继续",
              pinned().get(a_p["id"]) == first_fail_id, pinned())
        run(dict(repo.get_probe_by_name("probe-a")), False, "down after switch")
        check("换主后继续失败首条不变",
              pinned().get(a_p["id"]) == first_fail_id, pinned())
        # 页面能看到这条超出 20 条的首条失败
        client = app.test_client()
        html = client.get("/runs").get_data(as_text=True)
        check("runs 页面展示故障首条失败标记",
              "故障首条失败" in html and 'class="tag bad"' in html)
        # 换回主探针，避免影响后续场景
        repo.switch_primary("probe-main")

        print("== 场景 3：恢复后首条失败按普通规则淘汰 ==")
        run(a_p, True)                          # 成功恢复
        check("恢复后该实例故障留存被清除", a_p["id"] not in pinned(),
              pinned())
        check("首条失败已被淘汰（超出 20 条）",
              first_fail_id not in run_ids())
        check("视图回到 20 条", len(run_ids()) == HISTORY_LIMIT,
              len(run_ids()))
        # 恢复后再次失败 -> 记新的首条失败
        run(a_p, False, "down again")
        new_fail_id = db.execute("SELECT MAX(id) FROM probe_run").fetchone()[0]
        check("再次失败重新记首条失败",
              pinned().get(a_p["id"]) == new_fail_id, pinned())
        # 恢复成功后连跑，把新首条也挤出去 -> 淘汰
        run(a_p, True)
        for _ in range(25):
            run(main_p, True)
        check("恢复后首条失败最终被普通规则淘汰",
              new_fail_id not in run_ids())

        print("== 场景 4：删除探针后故障留存消失，按普通规则留存 ==")
        run(b_p, False, "b down")
        b_fail_id = db.execute("SELECT MAX(id) FROM probe_run").fetchone()[0]
        check("删除前 b 的故障被登记",
              pinned().get(b_p["id"]) == b_fail_id, pinned())
        # 先把它挤出最近 20 条，再删除
        for _ in range(25):
            run(main_p, True)
        check("b 的首条失败在删除前仍被保留",
              b_fail_id in [r["id"] for r in repo.history_view()])
        repo.delete_probe("probe-b")
        check("删除探针后故障留存记录消失", b_p["id"] not in pinned(),
              pinned())
        check("超出 20 条的首条失败随删除被淘汰",
              b_fail_id not in run_ids())
        # 另一台：删除时首条失败仍在最近 20 条内 -> 作为普通历史留下
        repo.add_probe("probe-c", "http://x/4")
        c_p = dict(repo.get_probe_by_name("probe-c"))
        run(c_p, False, "c down")
        c_fail_id = db.execute("SELECT MAX(id) FROM probe_run").fetchone()[0]
        repo.delete_probe("probe-c")
        check("首条失败若仍在最近 20 条内则按普通历史留存",
              c_fail_id in run_ids(), run_ids())

        print("== 场景 5：同名重建后，旧实例迟到的结果只进普通历史 ==")
        stale_a = dict(a_p)                      # 旧实例快照（id 已不存在）
        repo.delete_probe("probe-a")
        repo.add_probe("probe-a", "http://x/9")
        new_a = dict(repo.get_probe_by_name("probe-a"))
        check("同名重建得到新实例 id", new_a["id"] != stale_a["id"],
              (new_a["id"], stale_a["id"]))
        run(new_a, False, "new instance down")
        new_fail_id = db.execute("SELECT MAX(id) FROM probe_run").fetchone()[0]
        check("新实例的故障被登记",
              pinned().get(new_a["id"]) == new_fail_id, pinned())
        before = pinned()
        run(stale_a, False, "late old failure")   # 旧实例迟到失败
        late_fail_id = db.execute("SELECT MAX(id) FROM probe_run").fetchone()[0]
        check("旧实例迟到失败不登记故障（已删除实例）",
              late_fail_id not in pinned().values(), pinned())
        check("新实例故障不受影响", pinned() == before, (before, pinned()))
        run(stale_a, True)                        # 旧实例迟到成功
        check("旧实例迟到成功不结束新实例故障",
              pinned().get(new_a["id"]) == new_fail_id, pinned())
        check("旧实例迟到结果只进入普通历史",
              late_fail_id in run_ids())
        # 用同名旧实例的迟到失败把新实例故障挤出普通 20 条 -> 新实例仍保留
        for _ in range(25):
            run(main_p, True)
        check("新实例首条失败超出 20 条后仍保留",
              new_fail_id in run_ids(), run_ids())
        check("普通历史仍是 20 条 + 1 条故障首条",
              len(run_ids()) == HISTORY_LIMIT + 1, len(run_ids()))

        print("== 场景 6：入库与留存同一事务，写失败保留原状 ==")
        before_ids = run_ids()
        before_pinned = pinned()
        # 用临时触发器让故障留存表的写入失败（此时 probe_run 已插入）
        db.execute(
            "CREATE TRIGGER fail_pin BEFORE INSERT ON probe_first_failure "
            "BEGIN SELECT RAISE(ABORT, 'disk I/O error'); END"
        )
        db.commit()
        try:
            run(new_a, False, "should rollback")
            raised = False
        except sqlite3.DatabaseError:
            raised = True
        finally:
            db.execute("DROP TRIGGER fail_pin")
            db.commit()
        check("留存写失败时抛错", raised)
        check("结果行随之回滚，历史保持原状", run_ids() == before_ids,
              (before_ids, run_ids()))
        check("故障留存保持原状", pinned() == before_pinned)
        # 回滚后同一条仍能正常入库并登记
        run(new_a, False, "retry")
        retry_id = db.execute("SELECT MAX(id) FROM probe_run").fetchone()[0]
        check("重试入库成功且首条失败未被改写",
              pinned().get(new_a["id"]) == new_fail_id, pinned())
        check("重试结果在普通历史里", retry_id in run_ids())

        print("== 场景 9：跨进程重启后留存不变（启动时只收紧、不重建） ==")
        probe_id_for_restart = new_a["id"]
        fail_id_for_restart = new_fail_id
        app_path = os.path.join(tmp, "probe.db")

    # 同一数据库再起一个应用实例，模拟服务重启
    app_restart = create_app({
        "DB_PATH": app_path,
        "SAMPLE_BASE_URL": "http://localhost:8000",
        "SECRET_KEY": "t",
    })
    with app_restart.app_context():
        db = repo.get_db()
        total = db.execute("SELECT COUNT(*) FROM probe_run").fetchone()[0]
        check("重启后故障首条失败仍保留",
              fail_id_for_restart in [r["id"] for r in repo.history_view()],
              [r["id"] for r in repo.history_view()])
        restart_pinned = repo.pinned_first_failures()
        check("重启后留存表仍指向它",
              any(r["id"] == fail_id_for_restart for r in restart_pinned),
              [(r["id"], r["probe_name"]) for r in restart_pinned])
        check("重启不会额外增加行（20 + 1）", total == HISTORY_LIMIT + 1, total)

        print("== 场景 7：旧库升级保留最近 20 条，故障从新结果开始跟踪 ==")
    # 关闭应用，造一个没有 probe_id / 故障表的旧库
    legacy = os.path.join(tmp, "legacy.db")
    conn = sqlite3.connect(legacy)
    conn.executescript("""
        CREATE TABLE probe (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL UNIQUE,
            url TEXT NOT NULL,
            role TEXT NOT NULL CHECK (role IN ('primary', 'standby')),
            created_at TEXT NOT NULL DEFAULT (datetime('now')),
            updated_at TEXT NOT NULL DEFAULT (datetime('now'))
        );
        CREATE TABLE config_meta (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            resource_version INTEGER NOT NULL DEFAULT 1
        );
        CREATE TABLE probe_run (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            probe_name TEXT NOT NULL,
            probe_role TEXT NOT NULL,
            url TEXT NOT NULL,
            ok INTEGER NOT NULL,
            status_code INTEGER,
            elapsed_ms INTEGER,
            error TEXT,
            created_at TEXT NOT NULL DEFAULT (datetime('now'))
        );
        INSERT INTO probe (name, url, role) VALUES ('old-main', 'http://x/1', 'primary');
    """)
    conn.executemany(
        "INSERT INTO probe_run (probe_name, probe_role, url, ok) "
        "VALUES ('old-main', 'primary', 'http://x/1', ?)",
        [(0 if i % 2 else 1,) for i in range(35)],
    )
    conn.commit()
    old_ids = [r[0] for r in
               conn.execute("SELECT id FROM probe_run ORDER BY id")]
    conn.close()

    app2 = create_app({
        "DB_PATH": legacy,
        "SAMPLE_BASE_URL": "http://localhost:8000",
        "SECRET_KEY": "t",
    })
    with app2.app_context():
        db = repo.get_db()
        remaining = sorted(r["id"] for r in repo.recent_runs(100))
        check("升级后物理表收紧到最近 20 条",
              db.execute("SELECT COUNT(*) FROM probe_run").fetchone()[0] == 20)
        check("保留的正是旧库最后入库的 20 条",
              remaining == old_ids[-20:], (remaining, old_ids[-20:]))
        check("旧历史未生成故障留存", repo.pinned_first_failures() == [])
        check("旧库探针仍有 id", dict(repo.primary_probe())["id"] >= 1)
        # 旧结果不追溯：第一条新失败才是首条失败
        p = dict(repo.primary_probe())
        run(p, False, "new failure")
        new_id = db.execute("SELECT MAX(id) FROM probe_run").fetchone()[0]
        check("升级后第一条新失败被登记为首条失败",
              pinned().get(p["id"]) == new_id, pinned())
        # 新失败是最新一条，本来就在最近 20 条内，不应重复展示
        view = repo.history_view()
        check("升级后历史视图仍为 20 条且包含该首条失败",
              len(view) == 20 and new_id in [r["id"] for r in view],
              (len(view), new_id))

    shutil.rmtree(tmp, ignore_errors=True)
    print(f"\n结果：{PASS} 通过 / {FAIL} 失败")
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
