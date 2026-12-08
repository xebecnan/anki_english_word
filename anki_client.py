# coding: utf-8
"""AnkiConnect 客户端封装

导入阶段对 Anki 的全部访问都收拢在这一个模块：addNote、媒体库探测/上传、
可用性探测。之所以单独成模块而不留在 main.py：
1. 导入阶段（import_cards）与维护命令（-S / -r / fix_missing_media）都依赖
   这组调用，收拢后不用再互相 import 大而全的 main
2. AnkiConnect 本身没有官方 SDK，一个薄封装层方便将来换协议或加超时

为什么所有请求都带显式 timeout：默认「一条龙」在 Anki 离线时要快速探测并
放弃导入，不能让请求挂死拖住整个流程。
"""
import base64
import json
import os

import requests

ANKI_URL = 'http://localhost:8765'

# 探测 Anki 是否可用的超时；Anki 启动中/卡死时最多等这么久
PROBE_TIMEOUT = 2

# 媒体文件统一以 _eauto_ 前缀命名，且全小写。
# 为什么不能有大写字母：Anki 把新媒体文件加入媒体库时会把文件名整体小写化，
# 而 iOS 的文件系统大小写敏感。卡片引用若写成 _EAUTO_xxx.mp3，Windows 上照样
# 能播（大小写不敏感），iOS 上却永远找不到文件——本地看是「音频不存在」，
# 同步层面却一切正常，无从自愈。见 docs/adr/0002。
# 旧版脚本生成过无前缀 <word>.mp3，历史卡片仍引用旧名。
EAUTO_PREFIX = '_eauto_'


def _post(action, params=None, timeout=30):
    """发送单条 AnkiConnect 请求并返回 result；出错抛异常"""
    payload = {'action': action, 'version': 6}
    if params is not None:
        payload['params'] = params
    resp = requests.post(ANKI_URL, data=json.dumps(payload), timeout=timeout)
    data = json.loads(resp.text)
    err = data.get('error')
    if err:
        raise RuntimeError(f'{action} error: {err}')
    return data['result']


def anki_available():
    """探测 Anki（AnkiConnect）是否可用

    只做一次轻量 version 请求，用于默认流程决定「接着导入」还是
    「提示就绪词条数后退出」。
    """
    try:
        _post('version', timeout=PROBE_TIMEOUT)
        return True
    except Exception:
        return False


def add_note(note_fields, model_name):
    """添加一张卡片，返回 note id（成功）；失败抛异常

    allowDuplicate=False：Anki 按 note type 的首字段（本项目即 Sort Field =
    词条本身）查重。这是导入幂等性的兜底——插卡成功但归档前崩溃的词条，
    重跑导入时会命中查重而不是重复建卡。
    """
    deck_name = "English::Arnan's English Sentences"
    return _post('addNote', {
        'note': {
            'deckName': deck_name,
            'modelName': model_name,
            'fields': note_fields,
            'options': {'allowDuplicate': False},
        }
    })


def is_duplicate_error(exc):
    """判断 addNote 抛出的异常是否为「重复卡片」被 allowDuplicate 拦截

    重复不算失败：卡片已经在 Anki 里了（崩溃残留的导入中断），
    语义上等价于「已导入」，重跑才能继续推进而不是卡死在同一张卡上。
    """
    return 'duplicate' in str(exc).lower()


def media_file_exist(filename):
    """探测媒体库中是否存在指定文件名"""
    try:
        return bool(_post('retrieveMediaFile', {'filename': filename}))
    except RuntimeError:
        return False


def word_media_name(word):
    """词条音频在媒体库中的标准文件名（新命名规范）"""
    return EAUTO_PREFIX + os.path.basename(get_mp3_basename(word))


def get_mp3_basename(word):
    """词条对应的音频文件基名（空格转下划线并整体小写）

    必须与 Anki 实际存储的名字逐字符一致：Anki 会把新增媒体名小写化，
    大小写不同在 iOS 上等价于文件不存在（见 ADR 0002）。
    """
    return word.replace(' ', '_').lower() + '.mp3'


def ensure_media_file(media_name, local_path):
    """确保媒体库中存在 media_name 对应的音频，必要时从 local_path 上传

    返回 True 表示媒体库中现在一定有该文件。
    为什么只探测新命名而不探测旧命名：卡片字段引用的文件名在离线构卡时
    已固定为 _eauto_ 全小写新名，旧名 <word>.mp3 存在与否不影响卡片能否出声——
    新名缺失就补传，探测到旧名也不能跳过（否则新卡引用落空没声音）。
    """
    if media_file_exist(media_name):
        return True
    with open(local_path, 'rb') as f:
        data = base64.b64encode(f.read()).decode('utf-8')
    _post('storeMediaFile', {'filename': media_name, 'data': data})
    return True


def upload_mp3_file(local_path, filename=None):
    """把本地音频文件上传进媒体库，返回媒体文件名（-S / -r 等维护命令用）"""
    if filename is None:
        filename = EAUTO_PREFIX + os.path.basename(local_path)
    with open(local_path, 'rb') as f:
        data = base64.b64encode(f.read()).decode('utf-8')
    _post('storeMediaFile', {'filename': filename, 'data': data})
    return filename
