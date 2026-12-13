"""真实中文音乐「发现新歌」候选池构建器（纯标准库，仅用公开元数据，不碰任何音乐平台推荐接口）。

数据来源与版权边界：
- iTunes Search API（公开免密钥）：按艺人名查询正式发行曲目的元数据（歌名、艺人、专辑、流派、发行年份、精确时长）；
  不下载、不缓存、不分发任何音频。
- Wikidata / MusicBrainz（复用 enrich.py 缓存）：补充艺人的流派、性别、发行年代，503 时优雅降级。
- 透明的开源风格同侪表（STYLE_COHORTS）：按年代 / 流派 / 曲风聚类（如 00年代华语抒情、华语R&B灵魂、港乐粤语流行、
  华语独立另类、新生代流行），由用户已有曲库与偏好中的艺人自动匹配同风格同侪艺人，扩展 200–600 首库外真实曲目，
  并同时为库内/库外歌曲补齐可区分的 genre / subgenre / 年代 / 曲风标签。

所有外部响应均缓存于 `data/discover_cache.json`，重复运行几乎零网络请求；`--offline` 仅读本地缓存。
"""
from __future__ import annotations

import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

from ..catalog import Catalog, Track, normalize_key
from .enrich import COLLAB_SPLIT, MetaCache, decade_tag

USER_AGENT = "lxrec/0.3 (personal local music catalog metadata lookup)"
ITUNES_SEARCH_URL = "https://itunes.apple.com/search"

# 常见繁体 → 简体映射（用于把台湾/香港区 iTunes 元数据规整为简体，确保与洛雪曲库去重准确且 searchPlay 搜得更准）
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
    "們们偉伟剛刚淒凄購购頤颐傷伤憂忧傷伤餘余還还實实覺觉變变開开關关"
)
_T2S_MAP = str.maketrans(_T2S_SRC + _T2S_EXTRA[0::2], _T2S_DST + _T2S_EXTRA[1::2])


def to_simplified(text: str) -> str:
    return (text or "").translate(_T2S_MAP)


# iTunes primaryGenreName（繁/简/英）→ 统一中文主类
GENRE_NORMALIZE: Dict[str, str] = {
    "华语流行乐": "华语流行", "国语流行乐": "华语流行", "国语流行": "华语流行", "mandopop": "华语流行",
    "c-pop": "华语流行", "流行乐": "流行", "流行": "流行", "pop": "流行",
    "粤语流行乐": "粤语流行", "cantopop/hk-pop": "粤语流行", "cantopop": "粤语流行",
    "r&b/灵魂乐": "R&B/灵魂", "灵魂乐": "R&B/灵魂", "r&b/soul": "R&B/灵魂", "soul": "R&B/灵魂",
    "另类音乐": "独立/另类", "独立流行": "独立/另类", "alternative": "独立/另类", "indie pop": "独立/另类",
    "摇滚": "摇滚", "摇滚乐": "摇滚", "rock": "摇滚", "民谣": "民谣", "folk": "民谣",
    "嘻哈": "嘻哈/说唱", "嘻哈/说唱": "嘻哈/说唱", "hip-hop/rap": "嘻哈/说唱",
    "电子乐": "电子", "电子": "电子", "electronic": "电子", "舞曲": "电子", "dance": "电子",
    "爵士乐": "爵士", "爵士": "爵士", "jazz": "爵士", "原声带": "影视原声", "soundtrack": "影视原声",
}

# 透明的华语音乐风格同侪目录（用于基于用户已有艺人扩展同曲风、同年代、同场景的真实歌手）
# 每条：(cohort_id, genre, subgenre, tags, artists)
STYLE_COHORTS: List[Dict[str, Any]] = [
    {
        "id": "mando_00s_ballad",
        "genre": "华语流行",
        "subgenre": "00年代华语抒情",
        "tags": ["华语流行", "抒情", "旋律流行", "经典华语"],
        "artists": [
            ("林俊杰", "男声", ["唱作人", "钢琴", "R&B"]),
            ("周杰伦", "男声", ["唱作人", "中国风", "R&B"]),
            ("王力宏", "男声", ["唱作人", "R&B", "中国风"]),
            ("周传雄", "男声", ["唱作人", "伤感抒情"]),
            ("许嵩", "男声", ["唱作人", "中国风", "文艺"]),
            ("孙燕姿", "女声", ["抒情", "清澈女声"]),
            ("梁静茹", "女声", ["情歌", "治愈抒情"]),
            ("蔡健雅", "女声", ["唱作人", "都会抒情"]),
            ("张惠妹", "女声", ["爆发力", "情歌"]),
            ("林宥嘉", "男声", ["迷幻抒情", "唱腔细腻"]),
            ("杨宗纬", "男声", ["深情抒情", "情感浓烈"]),
            ("胡彦斌", "男声", ["唱作人", "R&B", "中国风"]),
            ("莫文蔚", "女声", ["都会抒情", "慵懒"]),
            ("汪苏泷", "男声", ["唱作人", "流行抒情"]),
            ("张杰", "男声", ["流行抒情", "高音"]),
            ("光良", "男声", ["钢琴", "治愈抒情"]),
            ("曹格", "男声", ["R&B", "爆发力"]),
            ("阿杜", "男声", ["沙哑男声", "伤感抒情"]),
        ],
    },
    {
        "id": "mando_rnb_soul",
        "genre": "R&B/灵魂",
        "subgenre": "华语R&B灵魂",
        "tags": ["R&B", "灵魂乐", "律动", "都会氛围"],
        "artists": [
            ("方大同", "男声", ["唱作人", "新灵魂乐", "爵士"]),
            ("陶喆", "男声", ["唱作人", "经典R&B", "蓝调"]),
            ("袁娅维", "女声", ["灵魂乐", "爵士", "R&B"]),
            ("单依纯", "女声", ["R&B", "细腻抒情"]),
            ("孙盛希", "女声", ["唱作人", "另类R&B"]),
            ("9m88", "女声", ["爵士", "新灵魂乐", "复古"]),
            ("韦礼安", "男声", ["唱作人", "民谣流行", "都会"]),
            ("卢广仲", "男声", ["唱作人", "民谣", "灵魂乐"]),
            ("余佳运", "男声", ["唱作人", "温柔R&B"]),
            ("颜人中", "男声", ["烟嗓", "R&B", "抒情"]),
            ("李荣浩", "男声", ["唱作人", "蓝调流行", "吉他"]),
            ("蔡徐坤", "男声", ["电子R&B", "流行舞曲"]),
            ("周兴哲", "男声", ["钢琴", "都会抒情", "R&B"]),
            ("顺子", "女声", ["经典R&B", "灵魂乐"]),
            ("李泉", "男声", ["钢琴", "爵士", "唱作人"]),
        ],
    },
    {
        "id": "cantopop_hk",
        "genre": "粤语流行",
        "subgenre": "港乐粤语抒情",
        "tags": ["粤语", "港乐", "叙事抒情"],
        "artists": [
            ("陈奕迅", "男声", ["港乐", "叙事抒情", "国粤双语"]),
            ("张敬轩", "男声", ["港乐", "唱作人", "深情"]),
            ("容祖儿", "女声", ["港乐", "抒情"]),
            ("杨千嬅", "女声", ["港乐", "叙事抒情"]),
            ("林家谦", "男声", ["港乐", "唱作人", "治愈"]),
            ("卫兰", "女声", ["港乐", "R&B", "女声"]),
            ("古巨基", "男声", ["港乐", "深情抒情"]),
            ("李克勤", "男声", ["港乐", "经典"]),
            ("谢霆锋", "男声", ["港乐", "摇滚抒情"]),
            ("陈慧娴", "女声", ["港乐", "经典复古"]),
            ("侧田", "男声", ["港乐", "R&B"]),
            ("AGA", "女声", ["港乐", "唱作人", "都会"]),
        ],
    },
    {
        "id": "mando_indie_alt",
        "genre": "独立/另类",
        "subgenre": "华语独立与氛围",
        "tags": ["独立", "另类", "氛围", "乐队/唱作"],
        "artists": [
            ("葛东琪", "男声", ["唱作人", "氛围感", "独立流行"]),
            ("郭顶", "男声", ["唱作人", "复古", "迷幻流行"]),
            ("告五人", "乐队", ["独立乐队", "流行摇滚", "氛围"]),
            ("落日飞车", "乐队", ["复古", "合成器流行", "浪漫氛围"]),
            ("陈粒", "女声", ["唱作人", "独立民谣", "文艺"]),
            ("房东的猫", "乐队", ["民谣", "治愈", "清澈女声"]),
            ("橘子海", "乐队", ["英伦摇滚", "夏日氛围", "独立乐队"]),
            ("草东没有派对", "乐队", ["独立摇滚", "情绪张力"]),
            ("傻子与白痴", "乐队", ["独立乐队", "暗黑氛围"]),
            ("理想混蛋", "乐队", ["独立乐队", "抒情摇滚"]),
            ("回春丹", "乐队", ["独立摇滚", "律动"]),
            ("苏打绿", "乐队", ["独立流行", "弦乐", "文艺"]),
            ("五月天", "乐队", ["流行摇滚", "励志"]),
            ("康姆士", "乐队", ["独立乐队", "复古摇滚"]),
        ],
    },
    {
        "id": "mando_10s_20s_pop",
        "genre": "华语流行",
        "subgenre": "10/20年代华语流行",
        "tags": ["华语流行", "现代流行", "叙事抒情"],
        "artists": [
            ("薛之谦", "男声", ["唱作人", "伤感抒情", "叙事"]),
            ("任然", "女声", ["治愈抒情", "古风流行"]),
            ("邓紫棋", "女声", ["唱作人", "爆发力", "流行摇滚"]),
            ("田馥甄", "女声", ["文艺流行", "细腻女声"]),
            ("毛不易", "男声", ["唱作人", "叙事民谣", "温暖"]),
            ("徐佳莹", "女声", ["唱作人", "细腻抒情"]),
            ("A-Lin", "女声", ["醇厚女声", "情歌"]),
            ("周深", "男声", ["空灵嗓音", "影视原声", "抒情"]),
            ("郁可唯", "女声", ["细腻女声", "影视原声"]),
            ("张碧晨", "女声", ["深情女声", "影视原声"]),
            ("赵雷", "男声", ["民谣", "木吉他", "叙事"]),
            ("焦迈奇", "男声", ["唱作人", "清新流行"]),
            ("蔡卓妍", "女声", ["甜美流行", "粤语"]),
            ("张韶涵", "女声", ["励志", "清亮高音"]),
            ("陈雪凝", "女声", ["民谣流行", "清新"]),
        ],
    },
]

# 艺人名归一化索引：norm_name → [(cohort, voice_tag, extra_tags, canonical_name), ...]
_ARTIST_COHORT_INDEX: Dict[str, List[Tuple[Dict[str, Any], str, List[str], str]]] = {}
for _cohort in STYLE_COHORTS:
    for _artist, _voice, _extra in _cohort["artists"]:
        _ARTIST_COHORT_INDEX.setdefault(normalize_key(_artist), []).append((_cohort, _voice, list(_extra), _artist))

# 过滤非原版伴奏/翻唱/电台串烧等噪音条目
_JUNK_TITLE_RX = re.compile(
    r"(伴奏|纯音乐版|消音版|karaoke|instrumental|ktv版|dj\s*版|dj舞曲|串烧|慢摇|remix版|翻唱|cover\b|片段|铃声|ringtone)",
    re.I,
)
_TITLE_DECOR_RX = re.compile(r"\s*[(\[（【](?:《[^》]*》[^)\]）】]*|电视剧[^)\]）】]*|电影[^)\]）】]*|网剧[^)\]）】]*|主题曲|片尾曲|插曲|片头曲)[)\]）】]\s*$")


def clean_track_title(raw: str) -> str:
    """繁体转简体并去掉冗长影视后缀，保留正常副标题（如 Live / Acoustic）。"""
    title = to_simplified((raw or "").strip())
    cleaned = _TITLE_DECOR_RX.sub("", title).strip()
    return cleaned or title


def normalize_genre(raw: str) -> str:
    if not raw:
        return ""
    simp = to_simplified(raw.strip())
    return GENRE_NORMALIZE.get(simp.lower(), GENRE_NORMALIZE.get(raw.strip().lower(), simp))


def artist_profile(artist_name: str) -> Optional[Dict[str, Any]]:
    """按归一化艺人名查内置开源风格同侪信息（支持合作曲拆主艺人）。"""
    if not artist_name:
        return None
    parts = [to_simplified(p.strip()) for p in COLLAB_SPLIT.split(artist_name) if p.strip()]
    hits = _ARTIST_COHORT_INDEX.get(normalize_key(to_simplified(artist_name)))
    if not hits and parts:
        for p in parts:
            hits = _ARTIST_COHORT_INDEX.get(normalize_key(p))
            if hits:
                break
    if not hits:
        return None
    cohort, voice, extra, canonical = hits[0]
    tags = list(dict.fromkeys(list(cohort["tags"]) + extra + ([f"人声:{voice}"] if voice else [])))
    return {
        "canonical": canonical,
        "cohort_id": cohort["id"],
        "genre": cohort["genre"],
        "subgenre": cohort["subgenre"],
        "voice": voice,
        "tags": tags,
    }


def backfill_catalog_taxonomy(catalog: Catalog) -> int:
    """给目录中缺少 genre / subgenre / 风格标签的曲目补齐风格分类（不覆盖已有非空字段与 lx_entries）。"""
    updated = 0
    for track in catalog.tracks.values():
        prof = artist_profile(track.artist_name)
        changed = False
        if prof:
            if not track.genre:
                track.genre = prof["genre"]
                changed = True
            if not track.subgenre:
                track.subgenre = prof["subgenre"]
                changed = True
            # 给曲目补上差异化风格标签（保留已有音频/MB/年代/人声标签）
            has_vocal = any(t.startswith("人声:") for t in track.tags)
            for tag in prof["tags"]:
                if tag.startswith("人声:") and has_vocal:
                    continue
                if tag not in track.tags:
                    track.tags.append(tag)
                    changed = True
        else:
            # 没在同侪表里的艺人：从已有标签推导 genre / subgenre，避免看板“流派/子流派”空白
            lower_tags = {t.lower() for t in track.tags}
            if not track.genre:
                if "cantopop" in lower_tags or "粤语" in lower_tags:
                    track.genre = "粤语流行"
                    changed = True
                elif "contemporary r&b" in lower_tags or "r&b" in lower_tags or "pop soul" in lower_tags:
                    track.genre = "R&B/灵魂"
                    changed = True
                elif "mandopop" in lower_tags or "c-pop" in lower_tags or "华语流行" in lower_tags:
                    track.genre = "华语流行"
                    changed = True
                elif "pop" in lower_tags:
                    track.genre = "流行"
                    changed = True
            if not track.subgenre and track.genre:
                decade = next((t.split(":", 1)[1] for t in track.tags if t.startswith("年代:")), "")
                track.subgenre = f"{decade}{track.genre}" if decade else track.genre
                changed = True
        if changed:
            updated += 1
    if updated:
        catalog.rebuild_tag_index()
    return updated


class ITunesClient:
    """iTunes Search API 轻量客户端（纯标准库，磁盘缓存，仅取歌曲元数据）。"""

    def __init__(self, cache: MetaCache, country: str = "tw",
                 fallback_countries: Sequence[str] = ("hk", "us"), timeout: float = 10.0):
        self.cache = cache
        self.country = country
        self.fallback_countries = list(fallback_countries)
        self.timeout = float(timeout)

    def _fetch_raw(self, term: str, country: str, limit: int) -> List[Dict[str, Any]]:
        key = f"itunes:song:{country}:{limit}:{term}"

        def fetch():
            params = urllib.parse.urlencode({
                "term": term,
                "entity": "song",
                "media": "music",
                "country": country,
                "limit": str(limit),
            })
            req = urllib.request.Request(f"{ITUNES_SEARCH_URL}?{params}",
                                         headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                    data = json.loads(resp.read().decode("utf-8"))
                    return data.get("results") or []
            except (urllib.error.URLError, TimeoutError, OSError, ValueError):
                return []

        res = self.cache.get(key, fetch)
        return res if isinstance(res, list) else []

    def search_artist_songs(self, artist: str, limit: int = 25) -> List[Dict[str, Any]]:
        """按艺人查正式曲目，主区域无结果时自动回退备用区域。"""
        countries = [self.country] + [c for c in self.fallback_countries if c != self.country]
        for country in countries:
            rows = self._fetch_raw(artist, country, limit)
            if rows:
                return rows
        return []


def _artist_matches(query_artist: str, returned_artist: str) -> bool:
    """确保 iTunes 返回的曲目确实属于该艺人（或合作曲包含该艺人），过滤翻唱和同名噪音。"""
    q = normalize_key(to_simplified(query_artist))
    r = normalize_key(to_simplified(returned_artist))
    if not q or not r:
        return False
    if q == r or q in r:
        return True
    # 英文艺名对照（如 us 区返回 JJ Lin / Eason Chan / Khalil Fong / Jay Chou）
    aliases = {
        "林俊杰": ("jjlin",), "方大同": ("khalilfong",), "陈奕迅": ("easonchan",),
        "周杰伦": ("jaychou",), "王力宏": ("leehomwang",), "陶喆": ("davidtao",),
        "孙燕姿": ("stefaniesun",), "梁静茹": ("fishleong",), "蔡健雅": ("tanyachua",),
        "张惠妹": ("amei", "amit"), "邓紫棋": ("gem",), "田馥甄": ("hebetien",),
        "林宥嘉": ("yogalin",), "五月天": ("mayday",), "苏打绿": ("sodagreen",),
        "落日飞车": ("sunsetrollercoaster",), "告五人": ("accusefive",),
        "张敬轩": ("hinschung", "hinscheung"), "莫文蔚": ("karenmok",),
        "蔡徐坤": ("kun", "caixukun"), "薛之谦": ("jokerxue",), "许嵩": ("vae",),
        "李荣浩": ("ronghaoli",), "周兴哲": ("ericchou",), "韦礼安": ("weibird",),
        "卢广仲": ("crowdlu",), "袁娅维": ("tiaray", "tia"),
    }
    return any(alias in r for alias in aliases.get(q, ()))


def select_discovery_artists(catalog: Catalog, pref_artists: Optional[Sequence[Tuple[str, float]]] = None,
                             max_artists: int = 36) -> List[Tuple[str, Optional[Dict[str, Any]], str]]:
    """基于用户已有曲库与偏好艺人，按同风格同侪组挑出待扩展艺人列表。

    返回 [(艺人名, cohort_dict | None, 扩展原因)]：
    1) 用户自己曲库/偏好里的艺人（发现他们还没被用户收藏的其他代表作）；
    2) 与用户曲库艺人落在相同风格同侪组（按用户艺人覆盖度排序）的同侪艺人，均衡覆盖各组保证多样性。
    """
    seed_artists: List[str] = []
    if pref_artists:
        for name, weight in pref_artists:
            if weight > 0 and name:
                seed_artists.append(to_simplified(name))
    # 再补充曲库里出现过的艺人（按曲数降序，保证核心口味优先，但不被单一艺人垄断）
    counts: Dict[str, int] = {}
    for t in catalog.tracks.values():
        if t.origin != "library" or not t.artist_name:
            continue
        for part in COLLAB_SPLIT.split(t.artist_name):
            p = to_simplified(part.strip())
            if p:
                counts[p] = counts.get(p, 0) + 1
    for name, _cnt in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0])):
        if name not in seed_artists:
            seed_artists.append(name)

    # 给每个风格组按“命中了多少位不同的用户艺人”打分（按不同艺人数，避免单一艺人 34 首歌垄断整个发现池）
    cohort_hits: Dict[str, int] = {c["id"]: 0 for c in STYLE_COHORTS}
    for name in seed_artists:
        for cohort, _v, _e, _c in _ARTIST_COHORT_INDEX.get(normalize_key(name), ()):
            cohort_hits[cohort["id"]] += 1

    # 按命中数排序，零命中的组也保留靠后位置用于温和跨曲风探索
    ordered_cohorts = sorted(STYLE_COHORTS, key=lambda c: (-cohort_hits[c["id"]], c["id"]))

    chosen: List[Tuple[str, Optional[Dict[str, Any]], str]] = []
    seen = set()

    def add(name: str, cohort: Optional[Dict[str, Any]], reason: str) -> None:
        key = normalize_key(to_simplified(name))
        if not key or key in seen or len(chosen) >= max_artists:
            return
        seen.add(key)
        chosen.append((to_simplified(name), cohort, reason))

    # 1. 先纳入用户自己的艺人（最多前 12 位），方便发现同一艺人库外曲目
    for name in seed_artists[:12]:
        prof = artist_profile(name)
        cohort = next((c for c in STYLE_COHORTS if prof and c["id"] == prof["cohort_id"]), None)
        add(name, cohort, "曲库艺人拓展")

    # 2. 按轮询（round-robin）从各相关风格同侪组挑选艺人，确保发现池流派均衡、不会全堆在一个流派
    active_cohorts = [c for c in ordered_cohorts if cohort_hits[c["id"]] > 0] or ordered_cohorts[:3]
    # 末尾也带上 1 个相邻未命中组作为惊喜探索池
    explore_cohorts = [c for c in ordered_cohorts if cohort_hits[c["id"]] == 0][:1]
    queues = [list(c["artists"]) for c in active_cohorts + explore_cohorts]
    cohort_of_q = active_cohorts + explore_cohorts
    while len(chosen) < max_artists and any(queues):
        progressed = False
        for idx, q in enumerate(queues):
            if not q or len(chosen) >= max_artists:
                continue
            artist_name, _voice, _extra = q.pop(0)
            c = cohort_of_q[idx]
            add(artist_name, c, f"同风格发现:{c['subgenre']}")
            progressed = True
        if not progressed:
            break
    return chosen


def discover_catalog(
    catalog: Catalog,
    cache: MetaCache,
    *,
    pref_artists: Optional[Sequence[Tuple[str, float]]] = None,
    max_tracks: int = 500,
    per_artist_tracks: int = 16,
    max_related_artists: int = 36,
    country: str = "tw",
    fallback_countries: Sequence[str] = ("hk", "us"),
    timeout: float = 10.0,
    offline: bool = False,
    on_progress: Optional[Callable[[int, int, str], None]] = None,
    itunes: Optional[ITunesClient] = None,
) -> Dict[str, Any]:
    """用公开元数据扩展「发现新歌」候选池，原地合并进 Catalog（不覆写用户已有曲库条目）。"""
    stats: Dict[str, Any] = {
        "artists_queried": 0,
        "artists_hit": 0,
        "added_tracks": 0,
        "updated_library": 0,
        "skipped_existing": 0,
        "total_discover": 0,
        "total_library": 0,
        "errors": [],
    }
    cache.offline = offline
    client = itunes or ITunesClient(cache, country=country, fallback_countries=fallback_countries, timeout=timeout)

    # 先给现有曲库补齐 genre / subgenre / 风格标签，确保库内外在同一语义空间
    stats["updated_library"] = backfill_catalog_taxonomy(catalog)

    # 建立用户已有曲库的归一化键集合（简体归一后去重，防止繁体变体重复）
    existing_keys = {
        normalize_key(to_simplified(t.title)) + "|" + normalize_key(to_simplified(t.artist_name)): t.id
        for t in catalog.tracks.values()
    }
    existing_discover = sum(1 for t in catalog.tracks.values() if t.origin == "discover")
    remaining_budget = max(0, int(max_tracks) - existing_discover)

    targets = select_discovery_artists(catalog, pref_artists=pref_artists, max_artists=max_related_artists)
    total_artists = len(targets)

    for idx, (artist, cohort, reason) in enumerate(targets, start=1):
        if remaining_budget <= 0:
            break
        if on_progress is not None:
            on_progress(idx, total_artists, f"发现中：{artist}（{idx}/{total_artists}）")
        stats["artists_queried"] += 1
        try:
            rows = client.search_artist_songs(artist, limit=max(per_artist_tracks * 2, 25))
        except Exception as exc:                      # noqa: BLE001
            stats["errors"].append(f"{artist}: {type(exc).__name__}: {exc}")
            continue
        if not rows:
            continue
        stats["artists_hit"] += 1
        prof = artist_profile(artist)
        per_artist_added = 0
        seen_titles_for_artist = set()

        for rank_idx, row in enumerate(rows):
            if per_artist_added >= per_artist_tracks or remaining_budget <= 0:
                break
            raw_title = str(row.get("trackName") or "").strip()
            raw_artist = str(row.get("artistName") or "").strip()
            if not raw_title or not raw_artist:
                continue
            if _JUNK_TITLE_RX.search(raw_title):
                continue
            if not _artist_matches(artist, raw_artist):
                continue
            title = clean_track_title(raw_title)
            if not title or _JUNK_TITLE_RX.search(title):
                continue
            title_norm = normalize_key(title)
            if not title_norm or title_norm in seen_titles_for_artist:
                continue
            seen_titles_for_artist.add(title_norm)

            # 显示艺人名优先简体标准名（合作曲保留简体原文）
            simp_artist = to_simplified(raw_artist)
            display_artist = artist if _artist_matches(artist, simp_artist) and not COLLAB_SPLIT.search(simp_artist) else simp_artist
            # 对 US 区返回纯英文艺名（如 JJ Lin）而我们在查“林俊杰”时，统一回标准中文名以便洛雪 searchPlay 精准匹配
            if display_artist.isascii() and not artist.isascii():
                display_artist = artist

            dedup_key = normalize_key(title) + "|" + normalize_key(display_artist)
            if dedup_key in existing_keys:
                # 顺手给已存在但缺专辑/时长/年代的曲库条目补 metadata
                old = catalog.get(existing_keys[dedup_key])
                if old is not None:
                    year = int((str(row.get("releaseDate") or "0"))[:4] or 0)
                    dtag = decade_tag(year) if year else None
                    if dtag and dtag not in old.tags:
                        old.tags.append(dtag)
                    if not old.album and row.get("collectionName"):
                        old.album = to_simplified(str(row["collectionName"]))
                    ms = int(row.get("trackTimeMillis") or 0)
                    if (not old.duration or old.duration == 240) and ms >= 30_000:
                        old.duration = ms // 1000
                stats["skipped_existing"] += 1
                continue

            album = to_simplified(str(row.get("collectionName") or "")).strip()
            duration = max(0, int(row.get("trackTimeMillis") or 0) // 1000)
            if duration and duration < 60:            # 过滤过短的过场/试听片段
                continue
            raw_genre = normalize_genre(str(row.get("primaryGenreName") or ""))
            genre = (prof["genre"] if prof else "") or raw_genre or (cohort["genre"] if cohort else "华语流行")
            year = int((str(row.get("releaseDate") or "0"))[:4] or 0)
            dtag = decade_tag(year) if year else None
            subgenre = (prof["subgenre"] if prof else "") or (cohort["subgenre"] if cohort else (f"{dtag.split(':',1)[1]}{genre}" if dtag else genre))

            tags: List[str] = []
            if prof:
                tags.extend(prof["tags"])
            elif cohort:
                tags.extend(cohort["tags"])
            if genre and genre not in tags:
                tags.append(genre)
            if raw_genre and raw_genre not in tags:
                tags.append(raw_genre)
            if dtag and dtag not in tags:
                tags.append(dtag)
            if COLLAB_SPLIT.search(display_artist):
                tags.append("合唱")
            tags = list(dict.fromkeys(tags))

            # 温和热度先验（排名靠前的代表作略高，范围 0.35..0.95）
            pop = round(max(0.35, 0.95 - 0.03 * rank_idx), 3)
            tid = f"d:{dedup_key}"
            track = Track(
                id=tid,
                title=title,
                artist_id=f"artist:{normalize_key(display_artist)}",
                artist_name=display_artist,
                album=album,
                genre=genre,
                subgenre=subgenre,
                tags=tags,
                popularity=pop,
                duration=duration or 240,
                origin="discover",
            )
            catalog.add(track)
            existing_keys[dedup_key] = tid
            stats["added_tracks"] += 1
            per_artist_added += 1
            remaining_budget -= 1

    catalog.rebuild_tag_index()
    stats["total_discover"] = sum(1 for t in catalog.tracks.values() if t.origin == "discover")
    stats["total_library"] = sum(1 for t in catalog.tracks.values() if t.origin != "discover")
    stats["cache"] = {"hits": cache.hits, "misses": cache.misses}
    return stats
