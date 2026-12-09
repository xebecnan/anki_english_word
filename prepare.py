# coding: utf-8
"""准备阶段：无需 Anki 的数据生产

产出中间产物供导入阶段（import_cards）搬运：
- 普通词条（default/名词/词组）：new_info/<word>，内容 {"raw": ..., "cards": [...]}
  - raw: LLM 原始输出（JSON 字符串或名词的文本），归档后仍可读、可重新构卡
  - cards: 离线构建好的卡片（model + fields + audio），导入阶段零构建逻辑
- 辨析组：new_info/compare_<w1_w2_...>，结构同上（raw = 整组例句数据）

为什么卡片字段在准备阶段就构建好：卡片里要写 [sound:文件名] 引用，
构建必须先于上传；而媒体文件名是确定性的（_eauto_ 前缀 + sanitize_name + 小写），
所以离线就能 100% 构建，导入阶段只剩「上传 + addNote + 归档」的纯搬运。
决策背景见 docs/adr/0001-准备与导入两阶段拆分.md；
为什么必须全小写见 docs/adr/0002-媒体引用必须与磁盘文件名逐字符一致.md

并发模型：词条级 ThreadPoolExecutor——普通词条一个任务、辨析组一个任务，
worker 内串行执行该词条的「LLM → 下载发音 → 构卡」。瓶颈是 LLM 调用
（单次可达 120s），词条级并发正好把它并行化，且实现比步骤级流水线简单。
LLMClient.chat 内部只有局部状态（requests 每次独立请求），多线程共用安全。
"""
import html
import json
import os
import random
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed

import requests
import yaml
from gtts import gTTS

import anki_client  # 只为媒体命名的唯一定义（EAUTO_PREFIX）；导入不代表需要 Anki 在线
import llm

# 启动即加载配置并构建 LLM 客户端；配置缺失/非法时打印原因并退出。
# 之所以在模块级做：原实现在 main.py 模块级读配置，保持行为一致，
# 所有调用点直接用 LLM_CLIENT，不用层层传参
CONFIG, LLM_CLIENT = llm.ensure_config()

# 代理仅用于 gTTS 等需要访问 Google 的服务；LLM API 请求不走代理
# 允许缺节点：不配置代理时 gTTS 直连（连不上会在重试后走有道/报错）
PROXIES = CONFIG.get('proxies') or {}

# 准备阶段并发数默认值：LLM 端点有排队波动，保守起步；CLI --workers 可覆盖
DEFAULT_WORKERS = 4

REQUIRED_TAGS = ('单词', '意思', '音标', '例句', '例句翻译')
ARCHIVED_DIR = 'archived'

# 非默认词条类型 → prompt 模板文件的映射，未命中的走通用单词模板 prompt_2.txt。
# 词组（短语动词/搭配）与单个单词的认知重点不同：学习者通常认识其中每个单词，
# 缺的是「什么场景用、可分性、小品词重音」，所以用专属模板。
# JSON 字段结构与单词一致，卡片仍复用 ShuffledCloze，差异只在内容生成层
PROMPT_FILE_BY_TYPE = {
    '词组': 'prompt_phrase.txt',
}

# 补位重试上限：某个单词的例句未通过校验时，最多重新生成多少「批」新例句去补位，
# 仍补不齐则接受减量（宁可少几张卡，也不硬塞质量可疑的句子）
# 按「批」而不是按「槽位」计数：例句被废往往是系统性的（如近义词组中
# 较少见词的例句总被判成更常见的近义词），按槽位重试会反复生成注定
# 失败的批次，LLM 调用成倍浪费
MAX_EXAMPLE_RETRY = 2

# gTTS 走代理靠临时改 HTTP_PROXY/HTTPS_PROXY 环境变量实现；环境变量是
# 进程级共享的，并发线程同时改/删会互相踩（一边刚 set 另一边就 del），
# 必须串行化
_GTTS_ENV_LOCK = threading.Lock()


# ------------------------------------------------------------
# 词条类型 → 卡片模型的映射（导入阶段按这里的 model 字段直接 addNote）
WORD_MODEL = 'ShuffledCloze'   # default / 词组
NOUN_MODEL = '基础'             # 名词
COMPARE_MODEL = '填空题'        # 辨析组逐句卡


# ------------------------------------------------------------
# 路径与文件系统状态机（new_info → archived 的唯一权威定义，
# import_cards 也从这里 import，保证两个阶段对状态的判定一致）
def sanitize_name(word):
    """把词条转成文件名安全的形式

    词组（如 drift off）含空格，而 Anki 的 [sound:...] 引用和媒体探测
    对带空格的文件名不可靠，统一转成下划线。
    只影响磁盘/媒体库文件名；卡片内容里显示的词条保持原样。
    """
    return word.replace(' ', '_')


def get_new_info_path_for_word(word):
    return os.path.join('new_info', sanitize_name(word))


def get_compare_info_path(word_list):
    """辨析组的中间产物路径（与已入库标记文件同名不同目录）"""
    name = 'compare_' + '_'.join(sanitize_name(w) for w in word_list)
    return os.path.join('new_info', name)


def get_archived_path_for_word(word):
    return os.path.join(ARCHIVED_DIR, time.strftime("%Y-%m"), sanitize_name(word))


def get_compare_done_path(word_list):
    """辨析组的「已入库」标记文件路径

    与普通词条一样走 new_info → archived 的归档动作，归档后的位置即
    历史上的标记文件位置，is_compare_done 的语义保持「已入库」不变。
    """
    name = 'compare_' + '_'.join(sanitize_name(w) for w in word_list)
    return os.path.join(ARCHIVED_DIR, time.strftime("%Y-%m"), name)


def is_word_archieved(word):
    for name in os.listdir(ARCHIVED_DIR):
        path = os.path.join(ARCHIVED_DIR, name)
        if not os.path.isdir(path):
            continue
        word_path = os.path.join(path, sanitize_name(word))
        if not os.path.isfile(word_path):
            continue
        return True
    return False


def is_compare_done(word_list):
    return os.path.exists(get_compare_done_path(word_list))


def get_mp3_path_for_word(word):
    return os.path.join('sound', f"{sanitize_name(word)}.mp3")


def mp3_exist_for_word(word):
    """本地是否已有该词条的音频

    为什么只查本地不查 Anki 媒体库：准备阶段必须在 Anki 离线时也能跑；
    音频只在 Anki 媒体库而本地没有的场合（历史词条 -f 重跑）重新下载
    一次即可，导入阶段会按确定性文件名上传覆盖，不影响正确性。
    """
    return os.path.exists(get_mp3_path_for_word(word))


def already_have_info_for_word(word):
    if os.path.exists(get_new_info_path_for_word(word)):
        return True
    if is_word_archieved(word):
        return True
    return False


# ------------------------------------------------------------
# wordlist.yaml 读取
def get_word_list():
    """从 wordlist.yaml 读取单词列表

    YAML 格式：
        en:
          default:
            - savvy
            - tribulation
          名词:
            - dough
        zh:
          default:
            - 你好

    返回: [(word, word_type, word_lang), ...]
    """
    words = []
    with open('wordlist.yaml', 'r', encoding='utf-8') as f:
        data = yaml.safe_load(f) or {}

    for lang, types in data.items():
        if not isinstance(types, dict):
            continue
        for word_type, word_list in types.items():
            # 跳过 compare 节点（辨析组由 get_compare_groups 处理）
            if word_type == 'compare':
                continue
            if not isinstance(word_list, list):
                continue
            for word in word_list:
                if not word or not isinstance(word, str):
                    continue
                word = word.strip()
                if word and not word.startswith('#'):
                    words.append((word, word_type, lang))

    return words


def get_compare_groups():
    """从 wordlist.yaml 读取辨析组

    YAML 格式：
        en:
          compare:
            - [fission, fissure]
            - [predicament, plight]

    返回: [(word_list, lang), ...]
    """
    groups = []
    with open('wordlist.yaml', 'r', encoding='utf-8') as f:
        data = yaml.safe_load(f) or {}

    for lang, sections in data.items():
        if not isinstance(sections, dict):
            continue
        compare_section = sections.get('compare', [])
        if not isinstance(compare_section, list):
            continue
        for word_list in compare_section:
            if isinstance(word_list, list) and len(word_list) >= 2:
                # 过滤空值和非字符串
                valid_words = [w.strip() for w in word_list if w and isinstance(w, str)]
                if len(valid_words) >= 2:
                    groups.append((valid_words, lang))

    return groups


def find_word_lang(word):
    """从 wordlist 查词条语言（含辨析组）；查不到按英语处理"""
    for w, _, word_lang in get_word_list():
        if w == word:
            return word_lang
    for word_list, word_lang in get_compare_groups():
        if word in word_list:
            return word_lang
    return 'en'


# ------------------------------------------------------------
# LLM 取释义
def load_info(info, word):
    parsed = { '单词': word }
    for line in info.splitlines():
        if '：' in line:
            tag, body = line.strip().split('：', 1)
            parsed[tag] = body
    return parsed


def check_info(info, word):
    parsed = load_info(info, word)
    for tag in REQUIRED_TAGS:
        if tag not in parsed:
            print(f'PARSE ERROR! tag:{tag} word:{word}')
            print('-----------------------------------')
            print(info)
            print('===================================')
            return False
    return True


def extract_valid_json_string(text):
    s = text.find('{')
    e = text.rfind('}')
    json_string = text[s:e+1]
    try:
        info = json.loads(json_string)
    except Exception:
        return None

    req_fields = ['word', 'pronunciation', 'definition', 'example1', 'example2', 'example3', 'example4', 'example5']
    for f in req_fields:
        if f not in info:
            return None
    return json_string


def get_word_info_new(word, word_type=None):
    prompt_file = PROMPT_FILE_BY_TYPE.get(word_type, 'prompt_2.txt')
    with open(prompt_file, 'r', encoding='utf-8') as f:
        prompt = f.read() + word
    # 重试已下沉到 LLMClient.chat 内部，这里只需捕获「重试耗尽」的失败
    try:
        gpt_answer = LLM_CLIENT.chat(prompt)
    except llm.LLMError as e:
        print(f'get_word_info_new failed: {e}')
        return None

    json_string = extract_valid_json_string(gpt_answer)
    if not json_string:
        print(f'PARSE ERROR!')
        print('-----------------------------------')
        print(gpt_answer)
        print('===================================')
    return json_string


def get_word_info_for_noun(word):
    prompt = f'''单词：{word}
意思：____
音标：/____/
例句：____
例句翻译：____'''
    try:
        info = LLM_CLIENT.chat(prompt)
    except llm.LLMError as e:
        print(f'get_word_info_for_noun failed: {e}')
        return None

    return check_info(info, word) and info or None


# ------------------------------------------------------------
# 发音下载（有道优先 → gTTS 兜底）
def get_pronunciation_mp3(word):
    # Set the URL for the Youdao online dictionary search
    url = f"https://dict.youdao.com/dictvoice?audio={word}&type=2"

    for retry in range(5):
        if retry > 0:
            print(f'Retrying... sleep for {2**retry} seconds')
            time.sleep(2 ** retry)
        try:
            response = requests.get(url)
            if response.ok:
                return response.content
            else:
                print(f'Request failed with status {response.status_code}, retry {retry + 1}')
        except Exception as e:
            print(f'Request failed with exception: {e}, retry {retry + 1}')
    return None


GOOGLE_TTS_URL = 'https://translate.google.com/translate_tts'

# Google TTS 产出的帧头：0xFFF3/0xFFF2 是 MPEG2 Layer III，0xFFE3/0xFFE2 是 MPEG2.5
_MP3_HEADS = (b'\xff\xfb', b'\xff\xfa', b'\xff\xf3', b'\xff\xf2', b'\xff\xe3', b'\xff\xe2')


def download_google_tts(word, lang, filepath, attempts=3):
    """gTTS 库失败时的兜底：直接请求 Google Translate 的老 TTS 接口

    为什么要兜底：gTTS 走的是 batchexecute 接口，在部分网络/代理下会
    SSL 中断（UNEXPECTED_EOF_WHILE_READING），而同一网络里 translate_tts
    老接口通常可用；两者产出的都是 24kHz 单声道 mp3，对卡片没有区别。
    用帧头校验响应，避免把 HTML 错误页当成音频写进媒体库。
    """
    params = {'ie': 'UTF-8', 'q': word, 'tl': lang, 'client': 'tw-ob'}
    headers = {'User-Agent': 'Mozilla/5.0'}
    # 显式带上配置里的代理：不传的话 requests 会直连，在没有直连能力的网络里
    # 会一直卡到超时（gTTS 靠环境变量拿代理，这里不能依赖那个时序）
    proxy_kwargs = {'proxies': PROXIES} if PROXIES else {}
    for attempt in range(attempts):
        if attempt:
            time.sleep(2 ** attempt)
        try:
            resp = requests.get(GOOGLE_TTS_URL, params=params, headers=headers,
                                timeout=30, **proxy_kwargs)
            if resp.ok and resp.content[:2] in _MP3_HEADS:
                with open(filepath, 'wb') as f:
                    f.write(resp.content)
                return True
            print(f'Google TTS 返回异常: status={resp.status_code} body={resp.content[:40]!r}')
        except Exception as e:
            print(f'Google TTS 请求失败: {e}')
    return False


def download_mp3_for_word(word, lang, use_google_sound):
    print(f'fetching MP3: {word}')
    filepath = get_mp3_path_for_word(word)
    # sound/ 目录可能尚不存在（如新 clone 后直接用 -r 重取单个单词），
    # 完整添加流程会被更早的步骤隐式创建，这里显式保证一下
    os.makedirs(os.path.dirname(filepath), exist_ok=True)

    # 尝试从有道获取
    if lang == 'en' and not use_google_sound:
        mp3_content = get_pronunciation_mp3(word)
        if mp3_content:
            with open(filepath, "wb") as f:
                f.write(mp3_content)
            return

        print(f'DOWNLOADED MP3 FAILED {word}')
        print('try google tts')

    # 尝试从 google translate 获取
    # gTTS 内部用 requests 下载，requests 会读 HTTP_PROXY/HTTPS_PROXY 环境变量；
    # 不配置代理时直接连（避免把空值写进环境变量）。
    # 环境变量是进程级共享的，并发线程必须持锁修改（见 _GTTS_ENV_LOCK）
    use_proxy = bool(PROXIES.get('http'))
    with _GTTS_ENV_LOCK:
        if use_proxy:
            assert 'HTTP_PROXY' not in os.environ
            assert 'HTTPS_PROXY' not in os.environ
            os.environ['HTTP_PROXY'] = PROXIES['http']
            os.environ['HTTPS_PROXY'] = PROXIES.get('https') or PROXIES['http']
        try:
            try:
                gTTS(text=word, lang=lang, slow=False).save(filepath)
            except Exception as e:
                # gTTS 的 batchexecute 接口会间歇性 SSL 中断；老接口通常还能用
                print(f'gTTS 失败（{e}），改试 Google Translate TTS 接口')
                if not download_google_tts(word, lang, filepath):
                    raise
        finally:
            if use_proxy:
                del os.environ['HTTP_PROXY']
                del os.environ['HTTPS_PROXY']


# ------------------------------------------------------------
# 中间产物读写（new_info/<word> = {"raw": ..., "cards": [...]}）
def save_word_entry(path, raw, cards):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    entry = {'raw': raw, 'cards': cards}
    with open(path, 'w', encoding='utf-8') as f:
        json.dump(entry, f, ensure_ascii=False, indent=1)


def load_word_entry(path):
    with open(path, 'r', encoding='utf-8') as f:
        return json.load(f)


# ------------------------------------------------------------
# 离线构卡：音频引用固定为确定性媒体文件名，不依赖 Anki 在线
def word_audio_name(word):
    """词条音频在媒体库中的文件名（卡片 [sound:...] 引用与导入上传共用）

    为什么整体小写、前缀取自 anki_client：Anki 会把新增媒体名小写化，而 iOS
    大小写敏感，名字差一个大小写就等于文件不存在（见 docs/adr/0002）。
    前缀只在这一处定义，避免 prepare 与 anki_client 两处常量各自漂移。
    """
    return anki_client.EAUTO_PREFIX + os.path.basename(get_mp3_path_for_word(word)).lower()


def build_anki_card(word, word_type, raw):
    """由 raw（LLM 原始输出）构建卡片字段；音频引用用确定性文件名"""
    audio_name = word_audio_name(word)
    if word_type == '名词':
        parsed = load_info(raw, word)
        return {
            '正面': parsed['例句'],
            '背面': parsed['例句翻译'],
            'Detail': f'{parsed["单词"]} {parsed["意思"]} {parsed["音标"]}',
            'Audio': f'[sound:{audio_name}]',
            'Sort Field': parsed["单词"],
            'QuestionHint': ''
        }

    info = json.loads(raw)
    def_ul = ''.join([f'<li><sub>{d}</sub></li>' for d in info['definition']])
    return {
        'Explain': '{{c1::' + info['word'] + '}}<br>' + f'<ul>{def_ul}</ul>',
        's1': info['example1'],
        's2': info['example2'],
        's3': info['example3'],
        's4': info['example4'],
        's5': info['example5'],
        'Back Extra': f'<b>{info["word"]}</b> {info["pronunciation"]}',
        'Sort Field': info['word'],
        'Audio': f'[sound:{audio_name}]',
    }


def make_card_entry(model_name, fields, audio_words):
    """统一的卡片描述结构，导入阶段按它执行「上传 + addNote」

    audio_words: 这张卡需要媒体库中存在的词条列表（按词条而非文件名记录，
    保持领域语义；导入时映射回媒体文件名）
    """
    return {
        'model': model_name,
        'fields': fields,
        'audio': [word_audio_name(w) for w in audio_words],
    }


# ------------------------------------------------------------
# 辨析组：例句生成 / 盲测分析 / 校验 / 构卡（全部离线）
def generate_comparison_sentences(word_list, focus=None):
    """为一组单词生成例句（每词5句）

    focus 不为空时表示「补位重试」场景：只为该词生成例句，
    但把组内其余词作为辨析参照一并列出，让新例句针对近义词做语境区分，
    而不是再产出“任何近义词都能填”的中性句子。

    返回: dict, 格式如:
        {
            "fission": {
                "definition": "名词，指分裂、裂变",
                "examples": ["Nuclear ___ is...", ...]
            },
            ...
        }
    """
    with open('prompt_compare_sentences.txt', 'r', encoding='utf-8') as f:
        prompt_template = f.read()

    if focus:
        # 补位场景：单词列表只列目标词，组内其余词放进「辨析参照」节，
        # 让模型明确知道竞争者是谁，而不是闷头生成“典型用法”
        words_str = f'- {focus}'
        siblings = [w for w in word_list if w != focus]
        sibling_lines = '\n'.join(f'- {w}' for w in siblings)
        focus_section = (
            '## 同组近义词（辨析参照，不要为它们生成例句）\n'
            f'{sibling_lines}\n\n'
            f'本次只需为 {focus} 生成例句，输出 JSON 只包含 "{focus}" 这一个键。\n'
            f'生成每个例句时都要与上面的近义词对比，确保在该句的语域、搭配和语境下，'
            f'{focus} 是比它们更贴切的最佳选择。\n\n'
        )
    else:
        words_str = '\n'.join([f'- {w}' for w in word_list])
        focus_section = ''

    prompt = prompt_template \
        .replace('{words}', words_str) \
        .replace('{focus_section}', focus_section)

    try:
        gpt_answer = LLM_CLIENT.chat(prompt)
    except llm.LLMError as e:
        print(f'generate_comparison_sentences failed: {e}')
        return None

    # 提取 JSON
    s = gpt_answer.find('{')
    e = gpt_answer.rfind('}')
    json_string = gpt_answer[s:e+1]

    try:
        result = json.loads(json_string)
        return result
    except Exception as e:
        print(f'PARSE ERROR in generate_comparison_sentences: {e}')
        print(gpt_answer)
        return None


def analyze_sentence(sentence, candidate_words):
    """盲测式分析句子中词汇替换的可能性

    为什么不把「目标词」单独标出来：例句是为某个词量身生成的，如果把目标词
    单独传给 LLM，它会锚定在目标词上倾向确认而非证伪，辨析就失去了独立性。
    这里只传打乱顺序的全部候选词，让 LLM 独立判断哪个最合适；
    判断结果与生成意图是否一致，由调用方校验——
    不一致说明例句本身没有体现目标词的独特用法，应丢弃而非硬选。

    不变量：answer 是唯一答案（即使多词可行，也只选语境下最地道的一个，
    其余词在 explanation 中如实说明可行程度）。
    """
    with open('prompt_compare_analysis.txt', 'r', encoding='utf-8') as f:
        prompt_template = f.read()

    # 打乱候选词顺序，消除 LLM 偏向列表靠前位置词的位置偏差
    words = list(candidate_words)
    random.shuffle(words)
    words_str = ', '.join(words)
    prompt = prompt_template \
        .replace('{sentence}', sentence) \
        .replace('{words}', words_str)

    try:
        gpt_answer = LLM_CLIENT.chat(prompt)
    except llm.LLMError as e:
        print(f'analyze_sentence failed: {e}')
        return None

    # 提取 JSON
    s = gpt_answer.find('{')
    e = gpt_answer.rfind('}')
    json_string = gpt_answer[s:e+1]

    try:
        result = json.loads(json_string)
        return result
    except Exception as e:
        print(f'PARSE ERROR in analyze_sentence: {e}')
        print(gpt_answer)
        return None


def build_comparison_card(sentence, analysis_result, all_words, audio_name):
    """构建辨析卡片（使用「填空题」Cloze 模型）

    正面（文字字段）：例句中答案词标记为 {{c1::...}}，下方一行列出候选词
    背面（Back Extra 字段）：答案、翻译、发音、逐词辨析
    """
    def esc(text):
        # LLM 返回的文本可能包含 <、& 等字符，不转义会破坏 HTML 排版
        return html.escape(str(text))

    answer = analysis_result.get('answer', '')

    # 填空题模型要求文字字段中存在 {{c1::...}} 标记，否则 Anki 会报“没有找到填空”错误：
    # 把例句中的 ___ 替换为答案词的 cloze 标记
    front = sentence.replace('___', '{{c1::' + esc(answer) + '}}')
    # 候选项单独一行显示；Anki 不渲染裸 '\n'，用 <br> 换行
    options_str = ' / '.join(esc(w) for w in all_words)
    front = f'{front}<br>( {options_str} )'

    # 构建 Back Extra
    translation = analysis_result.get('translation', '')
    analysis = analysis_result.get('analysis', [])

    # Anki 字段按 HTML 渲染，裸换行符 '\n' 会被折叠成一个空格（整段挤成一行），
    # 因此用块级 <div> 分行、<ul>/<li> 呈现辨析列表；
    # 区块间距用内联 margin，避免依赖模板的 CSS
    back_parts = [
        f'<div>答案: <b>{esc(answer)}</b></div>',
        f'<div style="margin-top: 0.4em">翻译：{esc(translation)}</div>',
        f'<div style="margin-top: 0.4em">[sound:{audio_name}]</div>',
    ]

    analysis_items = []
    for item in analysis:
        word = item.get('word', '')
        explanation = item.get('explanation', '')
        # 仅在 LLM 明确标记为错误时给词加删除线；
        # 字段缺失时保持原样，避免把答案词也划掉
        if item.get('is_correct') is False:
            word = f'<s>{esc(word)}</s>'
        else:
            word = esc(word)
        analysis_items.append(f'<li>{word}：{esc(explanation)}</li>')

    if analysis_items:
        back_parts.append('<ul>' + ''.join(analysis_items) + '</ul>')

    back = ''.join(back_parts)

    return {
        '文字': front,
        'Back Extra': back,
    }


def prep_one_comparison_sentence(example, word, word_list, label=''):
    """处理单个例句：校验 → 构卡（离线部分，原来耦合在 make_one_comparison_card 里）

    返回 (card, None)：校验通过，card 为构好的卡片 entry
    返回 (None, reason)：例句内容有问题被废弃，reason 为简短原因，可通过
        重新生成例句来补位
    """
    if not example or '___' not in example:
        print(f'    {label}格式不正确，跳过')
        return None, '格式不正确（缺少 ___ 占位符）'

    # 盲测分析：不告知目标词，让 LLM 独立判断
    analysis = analyze_sentence(example, word_list)
    if not analysis:
        # 打印原句：分析失败常见于例句触发了服务商的内容审核（如涉暴力、
        # 镇压类语境），留下原句才能定位是哪句话、要不要改写
        print(f'    {label}分析失败，跳过：{example}')
        return None, '分析失败'

    # 提示词已要求 answer 唯一，但 LLM 可能不遵守，这里兜底校验：
    # 1) answer 必须是词组内的单词，防止幻觉词/空值进卡片
    answer = str(analysis.get('answer', '')).strip()
    if answer not in word_list:
        print(f'    {label}答案 {answer!r} 不在词组 {word_list} 内，跳过')
        return None, f'答案 {answer!r} 不在词组内'
    analysis['answer'] = answer

    # 2) 盲测答案应与生成意图（目标词）一致；不一致说明例句没有
    #    真正体现目标词的独特用法，丢弃比硬选更有价值，
    #    同时避免了「答案与背面发音错位」的问题（音频按目标词取）
    if answer != word:
        print(f'    {label}盲测答案 {answer!r} 与目标词 {word!r} 不一致，丢弃该句')
        return None, f'盲测答案 {answer!r} 与目标词不一致'

    # 3) 强制「answer 唯一」不变量，避免卡片自相矛盾；
    #    解析文字仍保留「可行度相同」等说明，只是视觉上只标一个标准答案
    for item in analysis.get('analysis', []):
        if item.get('word') == answer:
            if not item.get('is_correct'):
                print(f'    {label}LLM 将答案词标为错误，已修正')
                item['is_correct'] = True
        elif item.get('is_correct'):
            print(f'    {label}LLM 标记了多个可行词，已将 {item.get("word")} 归为非答案')
            item['is_correct'] = False

    fields = build_comparison_card(example, analysis, word_list, word_audio_name(word))
    return make_card_entry(COMPARE_MODEL, fields, [word]), None


def fill_failed_slots(pending_retries, word_list, max_retry):
    """补位失败槽位：按单词分组重新生成例句，用新例句尽量填回所有失败槽位

    为什么按单词分组而不是每个失败槽位各自重试：
    例句被废往往是系统性的（同一个词的例句总因同样的原因不达标），
    按槽位重试会为每个槽位各生成一批注定失败的例句；按词分组后，
    每个词的重试批次数有上限（max_retry 批），一批新例句也顺带能补多个槽位。

    返回: filled（成功补位的例句数）
    """
    need_by_word = {}
    for word, _reason in pending_retries:
        need_by_word[word] = need_by_word.get(word, 0) + 1

    filled_cards = []
    for word, need in need_by_word.items():
        remaining = need
        for attempt in range(1, max_retry + 1):
            print(f'  补位 {word}（还差 {remaining} 句），第 {attempt}/{max_retry} 批重新生成例句...')
            retry_data = generate_comparison_sentences(word_list, focus=word)
            if not retry_data:
                continue

            for example in retry_data.get(word, {}).get('examples', []):
                card, reason = prep_one_comparison_sentence(example, word, word_list, label='补位例句 ')
                if card:
                    filled_cards.append(card)
                    remaining -= 1
                    if remaining == 0:
                        break
                # reason 不为 None 表示例句内容不合格，换下一句接着试
            if remaining == 0:
                break  # 该词所有槽位已补齐，无需再生成新批次
            # 一批新例句没能补齐剩余槽位，进入下一批（或耗尽后接受减量）

        if remaining > 0:
            print(f'  补位失败: {word}（{max_retry} 批新例句仍未补齐，缺 {remaining} 句），接受减量')

    return filled_cards


# ------------------------------------------------------------
# 准备任务（词条级并发的工作单元）
def get_configured_workers():
    """并发数：config.yaml 的 prepare.workers 节点优先，缺省 DEFAULT_WORKERS"""
    conf = CONFIG.get('prepare') or {}
    try:
        return int(conf.get('workers') or DEFAULT_WORKERS)
    except (TypeError, ValueError):
        return DEFAULT_WORKERS


def prepare_word(word, word_type, word_lang, force, use_google_sound, want_sound=True):
    """准备单个词条：取释义 → 下载发音 → 离线构卡 → 落盘 new_info

    want_sound=False 时跳过发音下载（-i 只取释义场景），
    词条会保存释义与卡片但保持未就绪（就绪要求音频齐备）。
    返回 True 表示该词条已就绪或早已就绪（幂等）；False 表示失败。
    """
    label = f'[{word}] '
    if is_word_archieved(word):
        if not force:
            print(f'{label}SKIP: 已入库')
            return True
        print(f'{label}FORCE: 重新准备')

    raw = None
    if not force and os.path.exists(get_new_info_path_for_word(word)):
        # 已有中间产物：跳过 LLM，只补缺失的部分（如上次音频下载失败）
        print(f'{label}SKIP: 已有释义数据')
        raw = load_word_entry(get_new_info_path_for_word(word))['raw']
    else:
        print(f'{label}fetching info...')
        if word_type == '名词':
            raw = get_word_info_for_noun(word)
        else:
            raw = get_word_info_new(word, word_type)
        if not raw:
            return False

    if want_sound:
        if not mp3_exist_for_word(word):
            download_mp3_for_word(word, word_lang, use_google_sound)
            if not mp3_exist_for_word(word):
                print(f'{label}FAIL: 下载发音失败')
                return False
        else:
            print(f'{label}音频已存在')

    # 离线构卡：只依赖 raw 和确定性文件名，不依赖 mp3 是否已存在
    fields = build_anki_card(word, word_type, raw)
    model = NOUN_MODEL if word_type == '名词' else WORD_MODEL
    card = make_card_entry(model, fields, [word])
    save_word_entry(get_new_info_path_for_word(word), raw, [card])
    print(f'{label}OK')
    return True


def prepare_compare_group(word_list, word_lang, force, use_google_sound):
    """准备一个辨析组：下载全组发音 → 生成例句 → 逐句校验构卡 → 落盘

    组是准备的最小单元：组内例句互相参照生成，部分重跑会破坏辨析语境。
    返回 True 表示整组就绪或早已就绪。
    """
    label = f'[compare: {", ".join(word_list)}] '
    info_path = get_compare_info_path(word_list)

    if is_compare_done(word_list):
        if not force:
            print(f'{label}SKIP: 已入库')
            return True
        print(f'{label}FORCE: 重新准备')
    elif os.path.exists(info_path) and not force:
        print(f'{label}SKIP: 已就绪待导入')
        return True

    # 1. 全组发音（音频只在 Anki 媒体库而本地没有时重新下载，导入会补传覆盖）
    for word in word_list:
        if not mp3_exist_for_word(word):
            download_mp3_for_word(word, word_lang, use_google_sound)
        if not mp3_exist_for_word(word):
            print(f'{label}FAIL: {word} 下载发音失败')
            return False

    # 2. 生成例句
    print(f'{label}生成例句...')
    sentences_data = generate_comparison_sentences(word_list)
    if not sentences_data:
        print(f'{label}FAIL: 生成例句失败')
        return False

    # 3. 逐句校验构卡（原 make_one_comparison_card 的离线部分）
    cards = []
    target_cards = 0
    pending_retries = []  # 内容不合格被废弃的例句，按 (word, 原因) 记录待补位
    for word in word_list:
        examples = sentences_data.get(word, {}).get('examples', [])
        print(f'{label}{word}: {len(examples)} 个例句')
        target_cards += len(examples)
        for ex_idx, example in enumerate(examples):
            card, reason = prep_one_comparison_sentence(example, word, word_list, label=f'{label}例句 {ex_idx + 1} ')
            if card:
                cards.append(card)
            else:
                pending_retries.append((word, reason))

    # 4. 补位重试：废弃的例句用该词的新例句补齐，仍失败则接受减量
    if pending_retries:
        print(f'{label}{len(pending_retries)} 个例句未通过校验，开始补位重试（每个单词最多 {MAX_EXAMPLE_RETRY} 批）')
    cards.extend(fill_failed_slots(pending_retries, word_list, MAX_EXAMPLE_RETRY))

    if not cards:
        print(f'{label}FAIL: 没有任何例句通过校验')
        return False

    save_word_entry(info_path, sentences_data, cards)
    print(f'{label}OK: {len(cards)}/{target_cards} 张卡片就绪（就绪不足不减判，导入照常搬运）')
    return True


def prepare_all(force=False, use_google_sound=False, workers=DEFAULT_WORKERS,
                want_sound=True, compare_only=False):
    """准备阶段入口：收集全部待办任务，词条级并发执行

    want_sound=False：只取释义+构卡（-i），不下载发音
    compare_only=True：只准备辨析组（-c）
    返回失败任务名列表（留在 wordlist 里，下次运行自动重试）。
    """
    tasks = []  # (名称, 可调用)
    if not compare_only:
        for word, word_type, word_lang in get_word_list():
            tasks.append((word, lambda w=word, t=word_type, l=word_lang:
                          prepare_word(w, t, l, force, use_google_sound, want_sound)))
    for word_list, word_lang in get_compare_groups():
        name = 'compare: ' + ', '.join(word_list)
        tasks.append((name, lambda wl=word_list, l=word_lang:
                      prepare_compare_group(wl, l, force, use_google_sound)))

    if not tasks:
        print('wordlist.yaml 没有待处理的词条')
        return []

    print(f'准备阶段：共 {len(tasks)} 个任务，并发 {workers}')
    failed = []
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {pool.submit(fn): name for name, fn in tasks}
        for future in as_completed(futures):
            name = futures[future]
            try:
                ok = future.result()
            except Exception as e:
                print(f'[{name}] 异常: {e}')
                ok = False
            if not ok:
                failed.append(name)

    print(f'准备完成：{len(tasks) - len(failed)}/{len(tasks)}')
    if failed:
        print('失败任务（重跑本命令可续作）：')
        for name in failed:
            print(f'  - {name}')
    return failed
