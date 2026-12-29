"""Exercise the installed web index against an isolated 10,000-chat archive."""
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic

from memory.archive import Archive
from memory.shared import SharedMemory, _tokens
from tools.web_archive.host import _web_index
from tests.recall_benchmark import CASES, HOLDOUT, HARD_NEGATIVES


def fixture(_):
    places = "南京 杭州 深圳 广州 长沙 天津 济南 西安 重庆 苏州".split()
    objects = "车辆 图书 音箱 行李 木材 礼盒 文件 衣物 物资 椅子".split()
    tasks = "接收 检查 整理 发放 转运 统计 领取 回收 登记 清点".split()
    destinations = "仓库 柜台 办公室 大厅 场馆 前台 东门 站台 门卫 教室".split()
    middle = {395 + i * 788: case[0] for i, case in enumerate(CASES + HOLDOUT)}
    for i in range(10000):
        text = (f"{places[i%10]}分部的{objects[i//10%10]}已经完成{tasks[i//100%10]}，"
                f"请在{destinations[i//1000]}签字。")
        if i in middle:
            text = middle[i]
        elif i == 0:
            text = "合唱团排练定在每周二晚上七点。"
        elif i == 4127:
            text = "天文摄影结束后，盖住镜头再拍十张暗场用于去噪。"
        elif i == 9999:
            text = "阳台上的薄荷要等表层土壤干燥后再浇水。"
        stamp = "2026-01-01T00:00:00Z" if i == 0 else "2026-11-01T00:00:00Z"
        yield "adapter:test", (str(i), "message", [("user", None, "user", text, stamp, 0, False)])


def run(models):
    with TemporaryDirectory() as folder:
        archive = Archive(Path(folder) / "personal.db")
        archive._ingest("one", "synthetic", fixture)
        index = _web_index(models, archive.path, "one")
        client = SharedMemory(archive, "one", "reader", read_sources=["adapter:test"], semantic=index)
        choir = "大家每星期哪天、几点碰头练歌？"
        for prompt, expected in (("星空照片中怎样消除传感器热噪点？", "4127"), (choir, "0"),
                                 ("盆里的香草什么时候需要补充水分？", "9999"),
                                 ("薄荷施肥间隔多久？", None), (choir, "0")):
            start = monotonic()
            result = client.recall(prompt)
            hits = result["hits"]
            print(f"{monotonic()-start:.3f}s", result["semantic_status"], len(index.cache),
                  [h["conversation_id"] for h in hits])
            assert 0 < len(index.cache) <= index.capacity
            if expected is None:
                assert not hits
            else:
                assert hits and hits[0]["conversation_id"] == expected
                assert not set(_tokens(prompt)).intersection(_tokens(hits[0]["text"]))
        start = monotonic()
        rounds = 1
        while client.warm(.65) == "partial":
            rounds += 1
            assert monotonic()-start < 120
        print("warm", len(index.cache), rounds, round(monotonic()-start, 3))
        assert len(index.cache) == 10000
        for i in (3, 6):
            prompt = (CASES + HOLDOUT)[i][1]
            assert client.recall(prompt)["hits"][0]["conversation_id"] == str(395 + i * 788)
        assert not client.recall(HARD_NEGATIVES[3])["hits"]
        start = monotonic()
        assert client.recall(choir)["hits"][0]["conversation_id"] == "0"
        print("hot", round(monotonic()-start, 3))


if __name__ == "__main__":
    run(Path("local/edge"))
