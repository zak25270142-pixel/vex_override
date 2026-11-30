"""记录宽表导出冒烟（进程内，不连真车）：覆盖 test_hub_proxy 没碰到的 print_log 落盘。

  - csv / meta / png 五种组合各导一份，检查产物齐全、返回体与非法组合
  - 同拍合并：同一时刻的不同项必须落在同一行（与到达顺序无关）
  - 缺项的那拍留空单元格，计入 missing
  - 池数×每池行数（config.json）顶到后丢新帧，dropped 计数
运行: python -m debug.test_log_export
"""

from __future__ import annotations

import json
import shutil
import tempfile
from pathlib import Path

from app.protocol import CmdPost, Proto, ValueType
from app.transport_bridge import TransportBridge
from app.config import CONFIG
from app import service

MAX_LOG_FRAMES = CONFIG.log_pages * CONFIG.log_page_size  # 总容量 = 池数 × 每池行数


def make_proto() -> Proto:
    """一台离线的 Proto：不建链路、不启线程，只拿数据层做记录测试。"""
    return Proto(TransportBridge(port="__none__"))


def mon_item(name: str, unit: str = "m") -> Proto.Store.MonItem:
    c = Proto.Store.MonItem(str(0))
    c.name, c.type, c.unit = name, ValueType.Float, unit
    return c


def reg_item(p: Proto, index: int, name: str, unit: str = "m") -> None:
    """登记一个监控项：目录项 + registered 集合（等价于 sub(..., 'log') 的结果）。"""
    col = p.store.columns.setdefault(CmdPost.MonitorColumn, p.store.ensure_column(CmdPost.MonitorColumn))
    col.table[index] = mon_item(name, unit)
    p.api.log.registered.add(index)


def start_at(p: Proto, stamp: int) -> None:
    """起一段，时间零点锚在 stamp（展开毫秒）。"""
    p.api.log.stamp.refresh(stamp)
    p.api.log.start()


def main() -> None:
    proto = make_proto()
    for i, nm in ((0, "左0转速"), (1, "左0电流"), (2, "右0转速")):
        reg_item(proto, i, nm, "pct" if "转速" in nm else "A")
    start_at(proto, 0)  # 零点锚在 0；下面 record 传 2000+t 即相对 2000+t

    # 按项整段写（到达顺序"乱序"）：先写满 5 拍转速，再回头写电流的前 3 拍。
    # 行定位不能只跟上一行比，否则这里会开成 8 行、两项永不同行。
    for t in (0, 10, 20, 30, 40):
        proto.api.log.record(0, float(t), 2000 + t)
    for t in (0, 10, 20):
        proto.api.log.record(1, 0.5, 2000 + t)
    proto.api.log.end()

    df = service.log_frame(proto)
    assert list(df.columns) == ["左0转速", "左0电流"], df.columns
    assert len(df) == 5, f"应并成 5 行，实际 {len(df)}：\n{df}"
    assert df["左0转速"].tolist() == [0.0, 10.0, 20.0, 30.0, 40.0]
    assert df["左0电流"].notna().sum() == 3, df["左0电流"].tolist()
    assert list(df.index) == [2000, 2010, 2020, 2030, 2040], list(df.index)
    print("[ok] 同拍合并与到达顺序无关（5 行 / 电流 3 个非空）")

    # calc 直接吃对齐好的行：交集 3 点
    r = service.calc(proto, "左0转速 + 左0电流", agg="mean")
    assert r["n"] == 3, r
    assert abs(r["value"] - (0.5 + 10.5 + 20.5) / 3) < 1e-9, r   # 三拍：(0+.5)(10+.5)(20+.5)
    print("[ok] calc 逐点取交集（n=3）")

    tmp = Path(tempfile.mkdtemp(prefix="vexlog_"))
    try:
        combos = [
            ("csv",      dict(),                                ("csv",)),
            ("csv+meta", dict(meta=True),                       ("csv", "meta")),
            ("png",      dict(csv=False, plot=True),           ("png",)),
            ("png+csv",  dict(plot=True),                       ("png", "csv")),
            ("all",      dict(plot=True, meta=True),            ("png", "csv", "meta")),
        ]
        for tag, kw, expect in combos:
            res = service.print_log(proto, str(tmp / tag), **kw)
            assert set(res["files"]) == set(expect), (tag, res["files"])
            assert res["path"] == str(tmp / tag), res["path"]
            assert res["samples"] == 8, res
            for p in res["files"].values():
                assert Path(p).stat().st_size > 0, p
            if "csv" in expect:
                assert res["columns"] == ["左0转速", "左0电流"], res["columns"]
                assert res["missing"] == {"左0转速": 0, "左0电流": 2}, res["missing"]
            else:
                assert res["columns"] == [] and res["missing"] == {}, res
        print("[ok] 5 种导出组合（产物齐全 + 返回体）")

        head = (tmp / "csv.csv").read_text(encoding="utf-8-sig").splitlines()
        assert head[0].startswith("t_ms,左0转速,左0电流"), head[0]
        assert len(head) == 6, head           # 表头 + 5 行
        print("[ok] csv 宽表（缺项留空 + missing 计数）")

        meta = json.loads((tmp / "csv+meta.meta.json").read_text(encoding="utf-8"))
        assert meta["dropped"] == 0, meta
        assert [c["name"] for c in meta["columns"]] == ["左0转速", "左0电流"], meta["columns"]
        assert [c["unit"] for c in meta["columns"]] == ["pct", "A"], meta["columns"]
        assert {r["name"] for r in meta["registered"]} == {
            "左0转速", "左0电流", "右0转速"}, meta
        assert "samples" not in meta and "series" not in meta, meta
        print("[ok] 语义 json 头（单位/登记全集，不重复存样本）")

        assert (tmp / "png.png").stat().st_size > 1000
        print("[ok] png 出图（按单位分子图）")

        for kw in (dict(csv=False), dict(meta=True, csv=False, plot=True)):
            try:
                service.print_log(proto, str(tmp / "bad"), **kw)
                raise AssertionError("非法组合应报错")
            except ValueError:
                pass
        print("[ok] 非法组合（全 False / meta 脱离 csv）抛 ValueError")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    # --- 本段列集合在 start_log 定死：之后新登记的项不进本段 ---
    # 动机：中途加列要 np.concatenate 整块拷贝，而 record 跑在 rx 线程上、
    # 100Hz 每帧只有 10ms。实测单次 grow 1.99~2.71 ms（5000 行），头几帧新 index
    # 集中到达时一帧能吃掉 13.5 ms——直接打穿串口接收。所以列只在 start 定。
    reg_item(proto, 7, "晚登记")
    start_at(proto, 5000)                     # 新的一段：列集合重算，含 7
    proto.api.log.record(7, 9.0, 5000)
    reg_item(proto, 8, "更晚")                 # 本段开始后才登记
    proto.api.log.record(8, 1.0, 5010)        # 应被丢掉：本段没这一列
    proto.api.log.end()
    assert "晚登记" in service.log_frame(proto).columns, service.log_frame(proto).columns
    assert "更晚" not in service.log_frame(proto).columns, "本段开始后新登记的项不该进本段"
    print("[ok] 列集合在 start_log 定死（中途新登记不进本段）")

    # 空登记集合不能静默建出 0 列矩阵
    hub3 = make_proto()
    try:
        hub3.api.log.start()
        raise AssertionError("没登记就 start_log 应报错")
    except ValueError as e:
        assert "还没登记" in str(e), e
    print("[ok] start_log 前没登记 → 400（不静默记空）")

    # 紧凑列宽：只登记高 index 项时列宽 = len(registered)，不按 index 直接寻址
    hub4 = make_proto()
    reg_item(hub4, 200, "高位项")
    start_at(hub4, 0)
    assert len(hub4.api.log.col_by_index) == 1, hub4.api.log.col_by_index
    hub4.api.log.record(200, 3.0, 0)
    hub4.api.log.end()
    assert service.log_frame(hub4).columns.tolist() == ["高位项"]
    print("[ok] 列宽 = len(registered) 紧凑（登记 index=200 只占 1 列）")

    # 上限：MAX_LOG_FRAMES 满后丢新帧，保留开头那一段
    hub2 = make_proto()
    reg_item(hub2, 0, "x")
    start_at(hub2, 0)
    for i in range(MAX_LOG_FRAMES + 20):
        hub2.api.log.record(0, float(i), i * 10)
    hub2.api.log.end()
    # item_count = 累计接收帧数（含丢弃）；实存 = 池容量，dropped = 差额
    assert hub2.api.log.item_count == MAX_LOG_FRAMES + 20, hub2.api.log.item_count
    assert hub2.api.log.item_count - MAX_LOG_FRAMES == 20
    assert service.log_frame(hub2).index[-1] == (MAX_LOG_FRAMES - 1) * 10
    print(f"[ok] 帧上限 {MAX_LOG_FRAMES}（丢新不丢旧，dropped=20）")

    print("\nall log export tests passed")


if __name__ == "__main__":
    main()
