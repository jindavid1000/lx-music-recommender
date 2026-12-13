"""歌曲目录模型：推荐引擎只认这里的 Track / Catalog。

运行时真实目录来源：洛雪播放记录 + 推荐推送记录 + （可选）MusicBrainz 元数据补全。
评测时由 data/generator.py 生成受控目录填充同一接口。
"""
from __future__ import annotations

import re
import unicodedata
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

from .linalg import Vector

# 常见繁体 → 简体映射（纯标准库，覆盖华语/粤语流行曲库常见异体字；保留 喆/嬅/珺 等艺人专名用字）
_T2S_SRC = (
    "傑倫愛說為問誰樂華語國粵詞專輯聲聽夢淚願錯過難離別歲遠舊憶飛雲風獨戀親溫傷痛遺實際邊總沒還給這個時間樣麼覺讓變點動節單唱演會現場錄鋼琴結電搖滾謠靈魂鄧孫楊張陳許薛劉黃梁謝蘇蔡蕭羅潘盧鄭譚鍾葉趙韓吳韋齊魚鳥島藍紅綠雙隻兩億萬氣燈燒煙塵霧橋樹陽陰曉殘斷碎飄墜擁寫畫讀講訴認許證記該談謎謹讚輕載輸轉輪輝輩鎖鎮鏡鐘鐵銀銅鑽鍵雷露靜響頁頂順須頌預頑頓領頭頻題額顏顛類顧顯飯飲飾餘館馬驅驗驚體髮鬧鬱魅魚鮮鯨鳳鳴鴉鴻鶴鷹鹽麗麥麵黨齒齡龍龜兒內冊凍涼淨凱劃劇劍勸辦務勝勞勢勵勻匯區協賣卻捲廠廳歷壓厭厲參叢號嘆嗎嗚嘗囉圍園圓圖團聖堅塊塗塵境增墮墜壞壯壽夠夥奪奮獎奧妝妳娛婦媽嬌嬰學寧審寬寵寶對導將尋層屆屬峽嵐嶺嶼巔幣師帳帶幀幫幹幾廣莊慶庫應廢廟龐棄強彈彌彎歸彥徑從復徹憂態懷懺懼懇憲憑憫慾慘慣慚慧慮慰憐憊憤懶懸戰戲戶拋掙捨掃授掌掛採探接控推掩措描提插揚換握揮援損搜搬搭搶攜摘摯撐撤撥撫播撲擇擊擋操擔據擠擬擴擺擾攝攤攪攬敵數整斂旋無晉晝暢暮曆曖曠曬書會朧機殺雜權條來極構槍楓標櫻棄棋棲檢業概榜榮樓樞樸橫檔檢檸檻櫃欄歎歡毀殺氣匯漢滿漸潔潛潤潮澀澤濃濁濕濟濤濫濱濺濾瀉瀏瀕瀧灣災煩煥煉煮熄燙熾燃爛爭牆犧狀猶狹獵獸獲產異當畢疊瘋癡療癒發盡監盤眾著睜瞭矯確碼磁禮禍禪稱稿積穩窮穿窗窩窺競筆簡算範篇築籃籌簽籍繫糾紀約納紐純紙級紛紡索細紳紹終組絕絞絡統絲經綁維綿緊線練緣編緩緬緯縛縣縫縮縱繁織繞繪繼續纏網罰罷罪置署罵羈義習翔翹翻翼耀聖聚聞聯聰職肯脫臉腦腳腸膠膩膽臟臨臺與興舉舍藝蒼苦英茂榮藥莉萊蓮獲菲萌萬落蔥蒂蔣蒙蒸蓄蓋藏薇薔蘭處虛虧蟲螢蟬衛衝衡裝裡補製複襯覆見規覓視覽觀觸計訊討訓託設診註評詠詢試詩話詳誇誌誓誕誘誠誤課誼調請諒論諦諧謙識譜警譯議護譽讀豈豐貝貞負財貢貧貨販貪貫責貴買貸費貼賀資賈賊賓賞賜賠賢賦質賭賴賺賽贈贏贖趕趣趨跡躍躲車軌軍軒軟較輔輛轟辦辨辭農迅這進違連遲追退送逃逆透逐途逝造逢週逸逼遇遊運遍達遙遜適遭遷選避邀邁郵鄰鄉釀釋針釣鈴銘鋒銷鋪錦錢錫鍋鍛鑒長門閃閉開閏閒悶閘閨閩閣閱闊關闡闢陰陸隊階際障隨險隱雜雞需震霍霸霹靜靠韋韻項頗顆飽餅養餐駛駝駿駐駕駁馳馭體鬆鬥魯鴉鴨鵝鹿麻點默"
)
_T2S_DST = (
    "杰伦爱说为问谁乐华语国粤词专辑声听梦泪愿错过难离别岁远旧忆飞云风独恋亲温伤痛遗实际边总没还给这个时间样么觉让变点动节单唱演会现场录钢琴结电摇滚谣灵魂邓孙杨张陈许薛刘黄梁谢苏蔡萧罗潘卢郑谭钟叶赵韩吴韦齐鱼鸟岛蓝红绿双只两亿万气灯烧烟尘雾桥树阳阴晓残断碎飘坠拥写画读讲诉认许证记该谈谜谨赞轻载输转轮辉辈锁镇镜钟铁银铜钻键雷露静响页顶顺须颂预顽顿领头频题额颜颠类顾显饭饮饰余馆马驱验惊体发闹郁魅鱼鲜鲸凤鸣鸦鸿鹤鹰盐丽麦面党齿龄龙龟儿内册冻凉净凯划剧剑劝办务胜劳势励匀汇区协卖却卷厂厅历压厌厉参丛号叹吗呜尝啰围园圆图团圣坚块涂尘境增堕坠坏壮寿够伙夺奋奖奥妆你娱妇妈娇婴学宁审宽宠宝对导将寻层届属峡岚岭屿巅币师帐带帧帮干几广庄庆库应废庙庞弃强弹弥弯归彦径从复彻忧态怀忏惧恳宪凭悯欲惨惯惭慧虑慰怜惫愤懒悬战戏户抛挣舍扫授掌挂采探接控推掩措描提插扬换握挥援损搜搬搭抢携摘挚撑撤拨抚播扑择击挡操担据挤拟扩摆扰摄摊搅揽敌数整敛旋无晋昼畅暮历暧旷晒书会胧机杀杂权条来极构枪枫标樱弃棋栖检业概榜荣楼枢朴横档检柠槛柜栏叹欢毁杀气汇汉满渐洁潜润潮涩泽浓浊湿济涛滥滨溅滤泻浏濒泷湾灾烦焕炼煮熄烫炽燃烂争墙牺状犹狭猎兽获产异当毕叠疯痴疗愈发尽监盘众着睁了矫确码磁礼祸禅称稿积稳穷穿窗窝窥竞笔简算范篇筑篮筹签籍系纠纪约纳纽纯纸级纷纺索细绅绍终组绝绞络统丝经绑维绵紧线练缘编缓缅纬缚县缝缩纵繁织绕绘继续缠网罚罢罪置署骂羁义习翔翘翻翼耀圣聚闻联聪职肯脱脸脑脚肠胶腻胆脏临台与兴举舍艺苍苦英茂荣药莉莱莲获菲萌万落葱蒂蒋蒙蒸蓄盖藏薇蔷兰处虚亏虫萤蝉卫冲衡装里补制复衬覆见规觅视览观触计讯讨训托设诊注评咏询试诗话详夸志誓诞诱诚误课谊调请谅论谛谐谦识谱警译议护誉读岂丰贝贞负财贡贫货贩贪贯责贵买贷费贴贺资贾贼宾赏赐赔贤赋质赌赖赚赛赠赢赎赶趣趋迹跃躲车轨军轩软较辅辆轰办辨辞农迅这进违连迟追退送逃逆透逐途逝造逢周逸逼遇游运遍达遥逊适遭迁选避邀迈邮邻乡酿释针钓铃铭锋销铺锦钱锡锅锻鉴长门闪闭开闰闲闷闸闺闽阁阅阔关阐辟阴陆队阶际障随险隐杂鸡需震霍霸霹静靠韦韵项颇颗饱饼养餐驶驼骏驻驾驳驰驭体松斗鲁鸦鸭鹅鹿麻点默"
)
_T2S_EXTRA = (
    "擱搁淺浅後后於于僅仅裏里傳传優优傾倾傘伞價价償偿偽伪儀仪滅灭溝沟滄沧滬沪"
    "漲涨澆浇測测渾浑湧涌湯汤準准漁渔灘滩灑洒漿浆滯滞滲渗滌涤崗岗妳你牠它衛卫"
    "敘叙嘔呕噓嘘噴喷嚇吓嚴严囁嗫囑嘱誰谁為为來来發发盡尽歲岁國国愛爱"
    "們们偉伟剛刚淒凄購购頤颐傷伤憂忧餘余還还實实覺觉變变開开關关"
    "員员醜丑倖幸騎骑啞哑術术創创綜综報报廬庐啟启葷荤亂乱佔占債债執执惡恶東东決决"
    "燼烬獄狱獅狮盪荡祕秘禱祷種种繡绣艦舰蠻蛮闖闯陣阵騰腾驕骄囈呓蔔卜恆恒"
    "專专絲丝丟丢喪丧烏乌喬乔亞亚畝亩僕仆倉仓佇伫傭佣俠侠侶侣偵侦側侧僑侨儲储"
    "兌兑沖冲況况減减湊凑凜凛凝凝鑿凿則则刪删剮剐劊刽劑剂剝剥勁劲勳勋匱匮廚厨"
    "廝厮厠厕廂厢廈厦岡岗"
)
_T2S_MAP = str.maketrans(_T2S_SRC + _T2S_EXTRA[0::2], _T2S_DST + _T2S_EXTRA[1::2])


def to_simplified(text: str) -> str:
    """Unicode NFKC 规整（如 凉→凉、⼀→一）+ 繁体转简体。"""
    if not text:
        return ""
    return unicodedata.normalize("NFKC", str(text)).translate(_T2S_MAP)


def normalize_key(text: str) -> str:
    """用于把“歌名+歌手”匹配到洛雪播放器状态的归一化键（繁简统一、去版本后缀与标点）。"""
    text = to_simplified(text or "")
    text = re.sub(r"\s*[-—–(（\[【].*$", "", text)  # 去掉“ - 歌手”“(Live)”等后缀
    return re.sub(r"[\s\-—–_·,，。!！?？'\"’‘`]", "", text).lower()


_SINGER_TOKEN_RX = re.compile(r"\s*(?:、|&|;|；|/|，|,|\||×|\bfeat\.?\b|\bft\.?\b|\bwith\b)\s*", re.I)
_TITLE_FEAT_RX = re.compile(r"[\(\[（【]\s*(?:feat\.?|ft\.?|featuring|with)\s+([^)\]）】]+)[\)\]）】]", re.I)


def _singer_tokens(singer: str, title: str = "") -> set:
    tokens = set()
    for part in _SINGER_TOKEN_RX.split(to_simplified(singer or "")):
        norm = normalize_key(part)
        if norm:
            tokens.add(norm)
    for m in _TITLE_FEAT_RX.finditer(to_simplified(title or "")):
        for part in _SINGER_TOKEN_RX.split(m.group(1)):
            norm = normalize_key(part)
            if norm:
                tokens.add(norm)
    full = normalize_key(singer or "")
    if full:
        tokens.add(full)
    return tokens


def tracks_equivalent(title_a: str, singer_a: str, title_b: str, singer_b: str) -> bool:
    """判断两组（歌名, 歌手）是否指向同一首歌（繁简统一、去版本后缀、兼容合作艺人展开如 林俊杰 vs 林俊杰、G.E.M.邓紫棋）。"""
    ta, tb = normalize_key(title_a), normalize_key(title_b)
    if not ta or ta != tb:
        return False
    sa, sb = normalize_key(singer_a), normalize_key(singer_b)
    if not sa or not sb:
        return True
    if sa == sb or sa in sb or sb in sa:
        return True
    return bool(_singer_tokens(singer_a, title_a) & _singer_tokens(singer_b, title_b))


@dataclass
class Track:
    id: str
    title: str
    artist_id: str
    artist_name: str
    album: str = ""
    mbid: Optional[str] = None
    artist_mbid: Optional[str] = None      # MusicBrainz 艺人 ID（lxrec enrich-tags 写入）
    bpm: Optional[float] = None            # 节奏（lxrec embed-audio 从音频估）
    energy_db: Optional[float] = None      # 整段能量 dBFS（同上）
    auto_tags: List[str] = field(default_factory=list)   # 由 enrich-tags 管理的标签，重算时整体替换
    genre: str = ""
    subgenre: str = ""
    mood: str = ""
    tags: List[str] = field(default_factory=list)
    popularity: float = 0.0
    duration: int = 240
    # 洛雪曲库里的可播放条目（音源 + ID + 专辑 + 时长 + 音质），由 `lxrec import-lx` 写入；
    # 有它的歌可以用 music/play 按 ID 精确播放，不必经过跨音源搜索。同一首歌可能有多个音源的条目。
    lx_entries: List[Dict[str, Any]] = field(default_factory=list)
    # 曲目来源："library"（用户洛雪曲库或已播放过） / "discover"（公开元数据扩展的库外发现候选）
    origin: str = "library"

    @property
    def key(self) -> str:
        return normalize_key(self.title) + "|" + normalize_key(self.artist_name)

    @property
    def playable_entries(self) -> List[Dict[str, Any]]:
        """能用来精确播放的条目（字段齐全），保持导入时的顺序。"""
        return [e for e in self.lx_entries if e.get("playable")]

    @property
    def label(self) -> str:
        return f"{self.title} - {self.artist_name}"


class Catalog:
    def __init__(self, tracks: Dict[str, Track], audio: Optional[Dict[str, Vector]] = None,
                 meta: Optional[Dict[str, Any]] = None):
        self.tracks: Dict[str, Track] = tracks
        # 音频 embedding 层的输入：track_id -> 向量。缺失的歌走降级路径。
        self.audio: Dict[str, Vector] = dict(audio or {})
        self.meta: Dict[str, Any] = dict(meta or {})
        self._keys: Dict[str, str] = {}
        self._by_title: Dict[str, List[str]] = {}
        self._by_tag: Dict[str, List[str]] = {}
        self.artists: Dict[str, str] = {}
        self.rebuild_tag_index()

    # ---------- 查询 ----------
    def get(self, track_id: str) -> Optional[Track]:
        return self.tracks.get(track_id)

    def lookup_key(self, title: str, singer: str) -> Optional[Track]:
        nt, ns = normalize_key(title), normalize_key(singer)
        exact = self.tracks.get(self._keys.get(nt + "|" + ns, ""))
        if exact is not None or not nt or not ns:
            return exact
        # 跨来源等价兜底：如推送的是 d:手心的蔷薇|林俊杰，洛雪回报的是 手心的蔷薇 - 林俊杰、G.E.M.邓紫棋
        q_tokens = _singer_tokens(singer, title)
        best: Optional[Track] = None
        best_score = (-1, -1)
        for tid in self._by_title.get(nt, ()):
            cand = self.tracks.get(tid)
            if cand is None:
                continue
            cs = normalize_key(cand.artist_name)
            c_tokens = _singer_tokens(cand.artist_name, cand.title)
            overlap = q_tokens & c_tokens
            if not overlap and not (cs and (cs in ns or ns in cs)):
                continue
            rank_key = (1 if cand.playable_entries else 0, len(overlap))
            if rank_key > best_score:
                best = cand
                best_score = rank_key
        return best

    def embedding(self, track_id: str) -> Optional[Vector]:
        return self.audio.get(track_id)

    def tracks_with_tag(self, tag: str) -> List[str]:
        return self._by_tag.get(tag, [])

    def rebuild_tag_index(self) -> None:
        """歌曲标签 / 艺人 / 列表发生变更后刷新内存倒排与归一化键索引（同键优先曲库可播条目）。"""
        self._keys = {}
        self._by_title = {}
        self._by_tag = {}
        self.artists = {}
        for t in self.tracks.values():
            existing_id = self._keys.get(t.key)
            if existing_id is None:
                self._keys[t.key] = t.id
            else:
                existing = self.tracks.get(existing_id)
                if existing is not None and not existing.playable_entries and t.playable_entries:
                    self._keys[t.key] = t.id
            nt = normalize_key(t.title)
            if nt:
                self._by_title.setdefault(nt, []).append(t.id)
            self.artists[t.artist_id] = t.artist_name
            for tag in dict.fromkeys(t.tags):
                self._by_tag.setdefault(tag, []).append(t.id)

    def add(self, track: Track, embedding: Optional[Vector] = None) -> str:
        """登记一首歌（已存在则返回原 id）。运行时洛雪播放了目录里没有的歌时用。"""
        if embedding is not None:
            self.audio[track.id] = embedding
        if track.id in self.tracks:
            return track.id
        self.tracks[track.id] = track
        self._keys[track.key] = track.id
        nt = normalize_key(track.title)
        if nt:
            self._by_title.setdefault(nt, []).append(track.id)
        self.artists[track.artist_id] = track.artist_name
        for tag in dict.fromkeys(track.tags):
            self._by_tag.setdefault(tag, []).append(track.id)
        return track.id

    def get_or_create(self, title: str, singer: str) -> Track:
        """按“歌名+歌手”找歌；找不到就登记一首元数据未知的歌（标签、流派为空）。"""
        found = self.lookup_key(title, singer)
        if found is not None:
            return found
        key = normalize_key(title) + "|" + normalize_key(singer)
        return self.tracks[self.add(Track(id=f"x:{key}", title=title, artist_id=f"artist:{normalize_key(singer)}",
                                          artist_name=singer, duration=0))]     # 时长 / 专辑未知：真实模式下由播放事件补全

    def ids(self) -> List[str]:
        return list(self.tracks.keys())

    def tagsets(self) -> Dict[str, List[str]]:
        return {tid: t.tags for tid, t in self.tracks.items()}

    def __len__(self) -> int:
        return len(self.tracks)

    # ---------- 持久化 ----------
    def to_dict(self) -> Dict[str, Any]:
        return {"meta": self.meta, "tracks": [asdict(t) for t in self.tracks.values()]}

    def save(self, path: Path) -> None:
        import json

        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(self.to_dict(), ensure_ascii=False), "utf-8")

    def save_embeddings(self, path: Path) -> None:
        import json

        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(self.audio), "utf-8")

    @classmethod
    def load(cls, path: Path, embeddings: Optional[Path] = None) -> "Catalog":
        import json
        from dataclasses import fields

        raw = json.loads(Path(path).read_text("utf-8"))
        valid = {f.name for f in fields(Track)}
        tracks = {t["id"]: Track(**{k: v for k, v in t.items() if k in valid}) for t in raw["tracks"]}
        audio: Dict[str, Vector] = {}
        if embeddings and Path(embeddings).exists():
            audio = json.loads(Path(embeddings).read_text("utf-8"))
        return cls(tracks, audio, raw.get("meta", {}))

    @classmethod
    def from_rows(cls, rows: Iterable[Dict[str, Any]]) -> "Catalog":
        """给 Last.fm 等真实数据适配器用的构造：直接吃字典行。"""
        tracks: Dict[str, Track] = {}
        for row in rows:
            tid = str(row["id"])
            tracks[tid] = Track(
                id=tid,
                title=str(row.get("title", tid)),
                artist_id=str(row.get("artist_id", row.get("artist_name", tid))),
                artist_name=str(row.get("artist_name", row.get("artist", ""))),
                album=str(row.get("album", "")),
                mbid=row.get("mbid"),
                genre=str(row.get("genre", "")),
                subgenre=str(row.get("subgenre", row.get("sub", ""))),
                mood=str(row.get("mood", "")),
                tags=list(row.get("tags", [])),
                popularity=float(row.get("popularity", 0.0)),
                duration=int(row.get("duration", 240)),
            )
        return cls(tracks)


def popularity_map(catalog: Catalog) -> Dict[str, float]:
    mx = max((t.popularity for t in catalog.tracks.values()), default=0.0)
    if mx <= 0:
        return {}
    return {tid: t.popularity / mx for tid, t in catalog.tracks.items()}
