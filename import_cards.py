# coding: utf-8
"""导入阶段：向 Anki 搬运已就绪的词条

只做三件事：上传音频到媒体库 → addNote → 归档（new_info → archived 并删
本地 mp3）。零 LLM 调用、零卡片构建逻辑——卡片字段在准备阶段已经离线
构建好，这里按 entry 里的 model/fields/audio 纯执行。

就绪判定（与准备阶段共用同一文件系统状态机）：
- 普通词条：new_info/<word> 存在（含 cards）且本地 mp3 存在且未归档
- 辨析组：new_info/compare_<words> 存在且全组本地 mp3 齐备且组未入库

幂等性：addNote 带 allowDuplicate=False，Anki 按 Sort Field（词条本身）
查重。插卡成功但归档前崩溃的词条，重跑导入会命中查重——重复不视为失败
（卡片已在 Anki 里，语义上等于已导入），归档动作照常完成，流程继续推进。
"""
import os

import anki_client
from anki_client import EAUTO_PREFIX
import prepare

# 导入阶段保持串行：AnkiConnect 是本地调用（毫秒级），并发收益为零


def local_path_for_media(media_name):
    """由媒体文件名反推本地缓存路径（sound/<basename>）

    媒体名统一小写（见 ADR 0002），而本地缓存仍按 sanitize_name 保留原始大小写，
    所以先试小写路径，不存在再回退——否则含大写字母的词条会反推不到本地音频。
    """
    basename = media_name[len(EAUTO_PREFIX):] if media_name.lower().startswith(EAUTO_PREFIX) else media_name
    lower_path = os.path.join('sound', basename.lower())
    return lower_path if os.path.exists(lower_path) else os.path.join('sound', basename)


def is_word_ready(word):
    """词条是否就绪：中间产物（含卡片）与本地音频齐备、未入库"""
    if is_word_archieved(word):
        return False
    info_path = prepare.get_new_info_path_for_word(word)
    if not os.path.exists(info_path):
        return False
    if not prepare.mp3_exist_for_word(word):
        return False
    return True


def is_group_ready(word_list):
    if prepare.is_compare_done(word_list):
        return False
    if not os.path.exists(prepare.get_compare_info_path(word_list)):
        return False
    return all(prepare.mp3_exist_for_word(w) for w in word_list)


def count_ready():
    """统计就绪词条数，返回 (就绪词条列表, 就绪辨析组列表)"""
    ready_words = [w for w, _, _ in prepare.get_word_list() if is_word_ready(w)]
    ready_groups = [wl for wl, _ in prepare.get_compare_groups() if is_group_ready(wl)]
    return ready_words, ready_groups


def print_ready_summary():
    """默认流程在 Anki 离线时的就绪情况提示"""
    ready_words, ready_groups = count_ready()
    if not ready_words and not ready_groups:
        print('没有就绪待导入的词条')
        return
    if ready_words:
        print(f'就绪待导入词条 {len(ready_words)} 个: {", ".join(ready_words)}')
    if ready_groups:
        print(f'就绪待导入辨析组 {len(ready_groups)} 个: '
              + '; '.join(', '.join(wl) for wl in ready_groups))
    print('启动 Anki 后重新运行本命令即可导入')


def ensure_audio_for_card(card):
    """确保卡片引用的音频都已进入媒体库

    返回 None 表示成功；返回字符串表示失败原因（本地缓存和媒体库都没有）。
    只探测卡片引用的新命名：媒体库已有则跳过上传，没有就补传——
    旧命名历史词条被重跑时正是靠这里补传新名，避免引用落空。
    """
    for media_name in card.get('audio', []):
        if anki_client.media_file_exist(media_name):
            continue
        local_path = local_path_for_media(media_name)
        if not os.path.exists(local_path):
            return f'音频缺失且媒体库无 {media_name}'
        anki_client.ensure_media_file(media_name, local_path)
    return None


def import_card(card, label):
    """导入单张卡片；重复卡按已导入处理

    返回 True 表示卡片已在 Anki 中（新建或原已存在）。
    """
    err = ensure_audio_for_card(card)
    if err:
        print(f'{label}FAIL: {err}')
        return False
    try:
        anki_client.add_note(card['fields'], card['model'])
    except RuntimeError as e:
        if anki_client.is_duplicate_error(e):
            print(f'{label}卡片已存在（查重拦截），按已导入处理')
            return True
        print(f'{label}FAIL: {e}')
        return False
    return True


def mark_word_as_added(word):
    """词条导入成功后的收尾：new_info 归档到 archived/YYYY-MM/ 并删本地 mp3"""
    new_info_path = prepare.get_new_info_path_for_word(word)
    archived_path = prepare.get_archived_path_for_word(word)
    mp3_path = prepare.get_mp3_path_for_word(word)

    if not os.path.exists(new_info_path):
        return False

    if os.path.exists(archived_path):
        os.unlink(archived_path)

    if os.path.exists(mp3_path):
        os.unlink(mp3_path)

    archived_sub_dir = os.path.dirname(archived_path)
    if not os.path.isdir(archived_sub_dir):
        os.makedirs(archived_sub_dir)

    os.rename(new_info_path, archived_path)
    return True


def mark_group_as_added(word_list):
    """辨析组导入成功后的收尾：中间产物归档为组标记文件，删全组本地 mp3

    归档位置与历史上的「已处理」标记文件一致（内容也是空格分隔的词组），
    保持已入库判定语义不变。
    """
    info_path = prepare.get_compare_info_path(word_list)
    done_path = prepare.get_compare_done_path(word_list)

    archived_sub_dir = os.path.dirname(done_path)
    if not os.path.isdir(archived_sub_dir):
        os.makedirs(archived_sub_dir)

    if os.path.exists(done_path):
        os.unlink(done_path)
    os.rename(info_path, done_path)

    for word in word_list:
        mp3_path = prepare.get_mp3_path_for_word(word)
        if os.path.exists(mp3_path):
            os.unlink(mp3_path)
    return True


def import_word(word):
    """导入单个词条，返回 True/False"""
    label = f'[{word}] '
    entry = prepare.load_word_entry(prepare.get_new_info_path_for_word(word))
    for card in entry.get('cards', []):
        if not import_card(card, label):
            return False
    mark_word_as_added(word)
    print(f'{label}已导入')
    return True


def import_group(word_list):
    """导入一个辨析组：全组音频 → 逐卡 addNote → 组收尾

    任何一张卡失败则整组不归档（留在 new_info，下次重跑续作；
    已成功卡片靠查重幂等，不会重复建卡）。
    """
    label = f'[compare: {", ".join(word_list)}] '
    entry = prepare.load_word_entry(prepare.get_compare_info_path(word_list))
    for card in entry.get('cards', []):
        if not import_card(card, label):
            return False
    mark_group_as_added(word_list)
    print(f'{label}已导入 {len(entry.get("cards", []))} 张卡片')
    return True


def import_all(groups_only=False):
    """导入全部就绪词条，返回失败名单

    groups_only=True：只导辨析组（-c 的导入半场）
    """
    ready_words, ready_groups = count_ready()
    if groups_only:
        ready_words = []
    total = len(ready_words) + len(ready_groups)
    if total == 0:
        print('没有就绪待导入的词条（先运行准备阶段）')
        return []

    print(f'导入阶段：{len(ready_words)} 个词条 + {len(ready_groups)} 个辨析组')
    failed = []
    for word in ready_words:
        if not import_word(word):
            failed.append(word)
    for word_list in ready_groups:
        name = 'compare: ' + ', '.join(word_list)
        if not import_group(word_list):
            failed.append(name)

    print(f'导入完成：{total - len(failed)}/{total}')
    if failed:
        print('未导入（修复后重跑 --import 可续作）：')
        for name in failed:
            print(f'  - {name}')
    return failed


# is_word_archieved 从 prepare 命名空间复用，方便外部脚本调用
is_word_archieved = prepare.is_word_archieved
