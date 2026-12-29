"""Synthetic cross-month retrieval probe. Never opens a user's archive."""
import argparse
import json
from statistics import median
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter

from memory.archive import Archive
from memory.semantic import SemanticIndex, local_encoder, local_reranker
from memory.shared import SharedMemory, _tokens
from tests.test_archive import chat

# The first item of each pair contains an evidence detail unavailable in the question.
CASES = [
    ("让神经元有自己的时钟，即便没有输入，内部状态也一直在变。反例是恒温箱。", "两次观测相隔很久时，网络怎样保留这段空白期里的变化？"),
    ("停电以后，逐条核对磁盘日志里的偏移量。上次最末尾少了半个汉字。", "设备突然断电重启，如何避免重复处理已消费的消息？"),
    ("为了不让先前意见影响第二位评委，暂时藏起其他人的结论。保留三张原图。", "怎样确保两名审稿者各自独立判断？"),
    ("相同邮件同时出现在两个收件箱，依据原始信头去重。忽略转发前缀。", "多个地址都收到一份通知，怎样只提醒一次？"),
    ("可以把模型权重切成更小的块，依次搬到显卡上。实验先试四份。", "显存装不下整个神经网络时如何运行推理？"),
    ("花盆底部探针干燥时再打开水阀，夜里禁止启动。", "怎样让阳台绿植按土壤湿度自动灌溉？"),
]
DISTRACTORS = [
    "时钟走慢了怎么更换电池？", "家里的网络经常断开，路由器设置在哪？",
    "电视剧第二季什么时候上映？", "邮箱里的旧照片如何整理？", "显卡风扇声音很大怎么办？",
    "阳台需要安装窗帘吗？", "怎么写一篇设备采购通知？", "两个地址之间坐什么公交车？",
]
NEGATIVES = ["怎样给孩子讲解潮汐？", "怎么在平底锅里做披萨？", "周末去哪儿赏秋？", "帮忙起草生日祝福。"]


# Keep these questions out of threshold selection. Each hard negative shares
# vocabulary with the archive but asks for an unrelated fact absent from it.
HOLDOUT = [
    ("我把每次备份的索引放在异地，周五会抽一个压缩包试着解开。", "以前怎么确认灾后能把文件恢复出来？"),
    ("录音笔剩余电量不足一成就自动写盘，红灯闪三下。", "采访设备快没电时怎样避免丢掉刚才的声音？"),
    ("温室里只有连续五次采样超标才会开启排风扇。", "大棚怎样防止传感器偶发尖峰误触发通风？"),
    ("译稿中人名的拼写统一按出版社给的对照表处理，例外用蓝色标注。", "之前如何让不同章节里的外国作者姓名保持一致？"),
    ("车库卷帘降到底时限位开关会切断马达供电。", "上回设计的自动门靠什么判断该停止向下运动？"),
    ("每张底片的背面都用软铅笔写下拍摄地点和编号。", "整理老照片时怎样知道当时是在哪儿取景的？"),
]
HOLDOUT_DISTRACTORS = [
    "恢复出厂设置后手机怎么配网？", "采访稿什么时候交给编辑？",
    "传感器的供电电压选多少？", "文章各章节的字数要求有变化吗？",
    "上回设计的运动手环用黑色表带。", "老照片上的霉斑能修好吗？",
]
HARD_NEGATIVES = [
    "备份服务的年度订阅多少钱？", "录音笔的保修期有多久？",
    "温室里的番茄是什么品种？", "出版社的邮寄地址是什么？",
    "车库租金每月几号交？", "铅笔是哪个品牌？",
]


# Old user statement, later user correction, paraphrase, unrelated attribute.
CORRECTIONS = [
    ("合唱团排练定在每周二晚上七点。", "更正，合唱团排练改到周四晚八点，周二取消。",
     "大家每星期哪天、几点碰头练歌？", "合唱团的指挥叫什么名字？"),
    ("借书证遗失后必须去总馆柜台挂失。", "更正，借书证丢了只能在小程序里报失，柜台已停办。",
     "图书馆的读者卡找不到了，该在哪儿冻结使用权限？", "借书证最多能借几本书？"),
    ("陶杯上釉后要烧到一千二百度。", "更正，陶杯釉烧的峰值是九百八十度，原来定得太高。",
     "做那批瓷器时窑温最高应该设多少？", "陶杯上釉用的是什么颜色？"),
    ("马拉松选手在体育场北门领取号码布。", "更正，马拉松号码布改在会展中心发放，北门不再设点。",
     "参加长跑比赛要去哪里拿胸前的编号牌？", "马拉松选手的报名费是多少？"),
    ("面团第一次发酵要等两小时。", "更正，面团初次醒发只需四十分钟，两小时就过头了。",
     "做面包揉完面以后，头一轮要静置多久？", "面团里的酵母放多少克？"),
    ("露营地允许带狗入住，只要拴绳即可。", "更正，露营地现在禁止犬只入内，牵着也不行。",
     "去那边搭帐篷过夜还能捎上家里的小狗吗？", "露营地有几个淋浴间？"),
]


# Regression cases that exposed false matches on a repeated topic name.
REVIEW = [
    ("小提琴的琴弦每隔半年换一套。", "更正，小提琴换弦周期缩短到三个月，半年太长。",
     "那把弓弦乐器多久需要重新装一组新弦？", "小提琴的琴弦用什么材质？"),
    ("海岛渡轮遇到六级风就停航。", "更正，海岛渡轮五级风就要停开，不能等到六级。",
     "去岛上的客船在风力达到几级时会取消班次？", "海岛渡轮单程票价是多少？"),
    ("旧报纸数字化扫描时每张存成彩色图片。", "更正，旧报纸扫描统一采用灰度模式，取消彩色。",
     "给往年报刊做电子副本还要保留原来的颜色吗？", "旧报纸扫描分辨率是多少？"),
    ("冰球训练要求每位队员带两根球杆。", "更正，冰球训练只需自备一根球杆，第二根由俱乐部提供。",
     "上冰练习时每个人得自己准备几支击球棒？", "冰球训练的护具能租吗？"),
    ("租房押金在退租当天原路返还。", "更正，租房押金改为交钥匙后七天到账，不再当日退回。",
     "搬走之后要等多久才能拿回那笔住房保证金？", "租房押金相当于几个月的房租？"),
    ("咖啡豆开封后应该放进冰箱冷藏。", "更正，咖啡豆拆袋后留在室温下密封保存，不要冷藏。",
     "烘焙过的豆子启封了还需要低温储存吗？", "咖啡豆开封后能用多少天？"),
]


# Both questions name the subject. Only the first asks about the stated fact.
PAIRED = [
    ("天文台参观必须提前三天在官网预约。", "去天文台看星星最晚要提前多久订名额？", "天文台晚上几点关门？"),
    ("洗碗机的滤网每周取出来冲洗一次。", "洗碗机里面拦食物残渣的那一层多久清理一回？", "洗碗机一次能装多少套餐具？"),
    ("无人机返航高度设为一百二十米，以避开山坡上的树。", "无人机自动飞回来时应该升到多高？", "无人机充满电能连续飞多久？"),
    ("博物馆寄存柜需要投入一枚硬币，取包时会退还。", "在博物馆暂时存放背包要准备什么零钱？", "博物馆允许在展厅拍照吗？"),
    ("手冲壶注水时保持细水流，从中心缓慢向外画圈。", "用手冲壶浇水时应该沿什么路线移动壶嘴？", "手冲壶的容量是多少毫升？"),
    ("缝纫机跳针时先检查机针有没有装反，平面应朝后。", "缝纫机漏掉几针时，针柄扁的那面该对着哪边？", "缝纫机的皮带是什么规格？"),
]


# Separate paraphrases and same-topic negatives for checking model conversion.
CONVERSION = [
    ("剧院迟到的观众须等到幕间休息才能入场。", "演出开场后才赶到，什么时候可以进去看戏？", "剧院观众席一共有多少排？"),
    ("自行车链条每骑三百公里补一次润滑油。", "脚踏车跑多远要给传动的金属链上油？", "自行车链条总共有几节？"),
    ("蜂箱入口一律朝东南摆放，避开西北风。", "养蜜蜂时让巢门对着哪个方向比较好？", "蜂箱入口应该留多宽？"),
    ("拼图缺件可凭盒底批次码向厂家申请补寄。", "发现少了几块拼板，要提供什么编号才能索取替换片？", "拼图的盒底印着哪家公司的商标？"),
    ("泳池浅水区供新手使用，水深是九十厘米。", "游泳馆里给初学者练习的那边有多深？", "泳池浅水区有几条泳道？"),
    ("交接班时夜班护士用红笔圈出尚未完成的事项。", "值夜的护理人员下班前怎样标记还没做完的任务？", "夜班护士交接班一般要花几分钟？"),
    ("羊毛围巾洗完平铺在干浴巾上阴干，不能悬挂。", "这条纯毛的围脖清洁过后怎样晾才不会拉长？", "羊毛围巾洗涤时能用柔顺剂吗？"),
    ("电梯检修期间，快递统一放在一楼值班室。", "升降机停用维护那几天，网购的包裹去哪儿取？", "电梯检修预计几号结束？"),
]


def run(semantic=None, *, holdout=False, corrections=False, review=False, paired=False, conversion=False):
    if sum((holdout, corrections, review, paired, conversion)) > 1:
        raise ValueError("Select one evaluation suite")
    cases, distractors, negatives_set = ((HOLDOUT, HOLDOUT_DISTRACTORS, HARD_NEGATIVES)
                                         if holdout else (CASES, DISTRACTORS, NEGATIVES))
    updates = REVIEW if review else CORRECTIONS if corrections else []
    if paired or conversion:
        triples = CONVERSION if conversion else PAIRED
        cases = [(text, query) for text, query, _ in triples]
        negatives_set = [negative for _, _, negative in triples]
    if updates:
        cases = [(old, query) for old, _, query, _ in updates]
        negatives_set = [negative for *_, negative in updates]
    direct = automatic = expanded = 0
    shared_terms = []
    if semantic is not None:
        semantic.cache.clear()
    with TemporaryDirectory() as folder:
        root = Path(folder)
        archive = Archive(root / "personal.db")
        fixture = []
        for i, text in enumerate([c[0] for c in cases] + distractors):
            lines = [text]
            if i < len(cases):
                if updates:
                    lines.extend(["好的。", updates[i][1]])
                terms = set().union(*map(_tokens, lines))
                shared_terms.append(sorted(terms.intersection(_tokens(cases[i][1]))))
            record = chat(lines, str(i))
            if updates and i < len(cases):
                record["mapping"]["m1"]["message"]["create_time"] = "2026-10-01T00:01:00Z"
                record["mapping"]["m2"]["message"]["create_time"] = "2026-10-05T00:00:00Z"
            record["mapping"]["m0"]["message"]["create_time"] = (
                "2026-10-01T00:00:00Z" if i < len(cases) else "2026-10-30T00:00:00Z")
            fixture.append(record)
        export = root / "fixture.json"
        export.write_text(json.dumps(fixture), encoding="utf-8")
        archive.import_file(export, "personal", binding="demo")
        client = SharedMemory(archive, "personal", "new-client", semantic=semantic,
                              read_sources=["chatgpt:demo"])
        ranks, negatives, timings = [], [], []
        for i, prompt in enumerate([c[1] for c in cases] + negatives_set):
            start = perf_counter()
            result = client.before_prompt(prompt, include_follow_up=bool(updates))
            timings.append(round((perf_counter() - start)*1000, 2))
            if semantic is not None and (result.get("semantic_status") != "ok"
                                         or result["method"] != "hybrid"):
                raise RuntimeError(result.get("semantic_status", "Missing semantic status"))
            ids = [h["conversation_id"] for h in result["hits"]]
            if i < len(cases):
                ranks.append(ids.index(str(i))+1 if str(i) in ids else None)
                if updates and ranks[-1]:
                    hit = result["hits"][ranks[-1]-1]
                    correction = updates[i][1]
                    direct += hit["text"] == correction
                    automatic += correction in (hit["text"], hit.get("follow_up", {}).get("text"))
                    context = client.request(dict(schema="memory.client/1", op="expand",
                                                  id=hit["id"], radius=2))
                    expanded += any(m["text"] == correction for m in context["messages"])
            else:
                negatives.append(len(ids))
        suite = "paired" if paired else "holdout" if holdout else "development"
        if conversion:
            suite = "conversion"
        report = dict(method=result["method"], suite=suite,
                    positive_count=len(cases), negative_count=len(negatives_set),
                    negative_queries_with_hits=sum(bool(n) for n in negatives),
                    first_query_ms=timings[0], warm_median_ms=round(median(timings[1:]), 2),
                    simulated_query_date="2026-11-01",
                    shared_terms=shared_terms,
                    target_ranks=ranks, hits_at_1=ranks.count(1), hits_at_3=sum(map(bool, ranks)),
                    negative_hit_counts=negatives, elapsed_ms=timings)
        if semantic is not None:
            report.update(semantic_status=result["semantic_status"])
        if updates:
            report.update(suite="review" if review else "corrections", corrections_in_hits=direct,
                          corrections_with_follow_up=automatic,
                          corrections_after_expand=expanded)
        return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--embedding-model", type=Path)
    parser.add_argument("--min-similarity", type=float)
    parser.add_argument("--reranker", type=Path)
    parser.add_argument("--min-relevance", type=float)
    suite = parser.add_mutually_exclusive_group()
    suite.add_argument("--conversion", action="store_true",
                       help="Compare model formats on additional paraphrases and negatives")
    suite.add_argument("--paired", action="store_true",
                       help="Test related and unrelated questions about the same named subject")
    suite.add_argument("--review", action="store_true",
                       help="Check frozen reranking settings on independent corrections and negatives")
    suite.add_argument("--corrections", action="store_true",
                       help="Measure direct and expanded access to later user corrections")
    suite.add_argument("--holdout", action="store_true",
                        help="Evaluate a fixed configuration on separate cases with hard negatives")
    args = parser.parse_args()
    if (args.embedding_model is None) != (args.min_similarity is None):
        parser.error("Specify both model directory and minimum similarity")
    if (args.reranker is None) != (args.min_relevance is None) or (args.reranker and not args.embedding_model):
        parser.error("Use --reranker and --min-relevance together with --embedding-model")
    options = dict(holdout=args.holdout, corrections=args.corrections, review=args.review,
                   paired=args.paired, conversion=args.conversion)
    baseline = run(**options)
    if args.embedding_model:
        start = perf_counter()
        index = SemanticIndex(local_encoder(args.embedding_model), args.min_similarity,
                              reranker=local_reranker(args.reranker) if args.reranker else None,
                              min_relevance=args.min_relevance)
        load_ms = round((perf_counter() - start)*1000, 2)
        hybrid = run(index, **options)
        if args.reranker:
            hybrid.update(reranker=args.reranker.name, min_relevance=args.min_relevance)
        hybrid.update(model_directory=args.embedding_model.name, threshold=index.threshold,
                      model_load_ms=load_ms)
        print(json.dumps(dict(lexical=baseline, hybrid=hybrid), indent=2))
    else:
        print(json.dumps(baseline, indent=2))
