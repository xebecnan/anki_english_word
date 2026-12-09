# coding: utf-8
"""Anki 媒体库审计与引用修复

为什么需要它（详见 docs/adr/0002）：
Anki 会把新加入媒体库的文件名整体小写化，而本项目离线构卡时写进字段的是
大写前缀 `_EAUTO_`（现已统一改为 `_eauto_`）。Windows 大小写不敏感，所以 PC 上
一切正常；iOS 大小写敏感，
于是这批卡的音频「文件在、名字对不上」，表现成音频不存在、且怎么同步都救不回来
（媒体层面没有缺失，缺的是引用文本的精确匹配）。

因此判断有没有问题、以及修复，都只能以 Anki 的实际状态为准：
媒体库目录里真实存在哪些文件名（磁盘）、卡片里真实引用了哪些文件名（字段）。
不能靠「文件名 = 词条派生」反推，也不能靠 archived/ 里的历史记录。

audit 只读；fix / format 默认也是只读（打印计划），必须 --apply 才写。

另一类同源故障：文件扩展名是 .mp3，内容却是 WAV 等别的容器。桌面端按内容探测
格式所以能播，iOS 按扩展名选解码器，拿 MP3 解析器解 WAV 数据会报 'fmt?'
（NSOSStatusErrorDomain 1685348671）。format 动作负责把这类文件转成真 mp3。
"""
import argparse
import base64
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time

import anki_client

# `[sound:xxx.mp3]` 是 Anki 唯一的音频引用语法；本项目所有模型的音频都用它，
# 而且引用位置不统一（普通/名词模型在 Audio 字段，辨析组嵌在 Back Extra 的 HTML 里），
# 所以这里不分字段、不分模型地全量扫，避免漏掉某种模板
SOUND_REF_RE = re.compile(r'\[sound:([^\]\n]+)\]')

# 本项目用到的模型（prepare.py 的硬编码）。仅在 re: 查询不可用时用于兜底搜索
PROJECT_MODELS = ['ShuffledCloze', '基础', '填空题']

MAX_LIST = 40


# ------------------------------------------------------------
# 读取：把 Anki 的实际状态拉下来
def media_names(pattern='*'):
    """媒体库目录里的真实文件名（按磁盘内容，不看 DB）"""
    return anki_client._post('getMediaFilesNames', {'pattern': pattern}) or []


def find_notes(query):
    return anki_client._post('findNotes', {'query': query}) or []


def find_notes_with_sound():
    """找出引用了音频的卡片，返回 (note_ids, 实际生效的查询)

    不同 Anki 版本支持的搜索语法不一致，`re:` 是较新版本才有的；
    老版本只能按模型名逐个搜再合并。这里逐级降级，并把用了哪个查询打印出来，
    免得「查询写错导致 0 结果」被误读成「没有卡片引用音频」。
    """
    tried = []
    re_query = r're:\[sound:'
    try:
        ids = find_notes(re_query)
        tried.append((re_query, len(ids)))
        if ids:
            return ids, re_query
    except RuntimeError as e:
        tried.append((re_query, f'不支持: {e}'))

    ids = []
    for model in PROJECT_MODELS:
        query = f'note:{model}'
        try:
            found = find_notes(query)
            tried.append((query, len(found)))
            ids.extend(found)
        except RuntimeError as e:
            tried.append((query, f'失败: {e}'))

    ids = list(dict.fromkeys(ids))
    print('搜索方式试探: ' + ', '.join(f'{q} → {n}' for q, n in tried))
    return ids, ('note:* 合并' if ids else None)


def notes_info(ids, chunk=200):
    out = []
    for i in range(0, len(ids), chunk):
        out.extend(anki_client._post('notesInfo', {'notes': ids[i:i + chunk]}) or [])
    return out


def extract_refs(note):
    """返回该卡片里的 [(文件名, 所在字段名), ...]"""
    refs = []
    for field_name, field in (note.get('fields') or {}).items():
        for m in SOUND_REF_RE.finditer(field.get('value') or ''):
            refs.append((m.group(1).strip(), field_name))
    return refs


def collect(words=()):
    """采集一次完整快照，供 audit 与 fix 共用

    为什么要一次性把 names / notes / refs 都抓下来：
    大小写判断必须拿「磁盘上的真实名字」和「字段里的引用」两边的原始字符串比对，
    任何一边经过规范化都会掩盖问题。
    """
    names = media_names('*')
    exact_names = set(names)
    lower_map = {}
    for name in names:
        lower_map.setdefault(name.lower(), []).append(name)

    ids, query = find_notes_with_sound()
    notes = notes_info(ids) if ids else []

    refs = []
    for note in notes:
        for ref, field in extract_refs(note):
            refs.append({
                'ref': ref,
                'field': field,
                'note_id': note.get('noteId'),
                'model': note.get('modelName', ''),
            })

    exact, case_only, missing = [], [], []
    for item in refs:
        ref = item['ref']
        if ref in exact_names:
            exact.append(item)
        elif ref.lower() in lower_map:
            # Windows 大小写不敏感：PC 上播放正常，iOS 大小写敏感 → 永远找不到
            item['actual'] = lower_map[ref.lower()][0]
            case_only.append(item)
        else:
            missing.append(item)

    return {
        'names': names,
        'notes': notes,
        'query': query,
        'refs': refs,
        'exact': exact,
        'case_only': case_only,
        'missing': missing,
    }


def _print_refs(title, rows, limit=MAX_LIST):
    print(f'\n{title}: {len(rows)}')
    for i, row in enumerate(rows):
        if i >= limit:
            print(f'  ... 另有 {len(rows) - limit} 条')
            break
        print('  ' + row)


def audit(words=()):
    snap = collect(words)
    names, notes = snap['names'], snap['notes']
    case_only, missing = snap['case_only'], snap['missing']

    used = {i['ref'] for i in snap['exact']} | {i['actual'] for i in case_only}
    unused = [n for n in names if n not in used]

    print(f'\n媒体库文件: {len(names)} 个；引用音频的卡片: {len(notes)} 张（查询: {snap["query"]}）')
    print(f'音频引用: {len(snap["refs"])} 条（来自 {len(notes)} 张卡）')
    print(f'  精确匹配: {len(snap["exact"])}')
    print(f'  仅大小写不同: {len(case_only)}')
    print(f'  媒体库里完全没有: {len(missing)}')
    print(f'  无卡片引用的媒体文件: {len(unused)}')

    _print_refs('引用只差大小写（Windows 假象，iOS 必挂）', [
        f'{i["ref"]} → {i["actual"]}  ← note {i["note_id"]} [{i["model"]}.{i["field"]}]'
        for i in case_only])

    _print_refs('媒体库里完全没有的引用', [
        f'{i["ref"]}  ← note {i["note_id"]} [{i["model"]}.{i["field"]}]'
        for i in missing])

    _print_refs('无卡片引用的 _eauto_ 媒体文件（孤儿）', [
        n for n in sorted(unused) if n.lower().startswith(anki_client.EAUTO_PREFIX.lower())])

    if words:
        print('\n--- 指定词条 ---')
        actual_by_lower = {n.lower(): n for n in names}
        for word in words:
            canonical = anki_client.word_media_name(word)
            actual = actual_by_lower.get(canonical.lower())
            hit = [i for i in snap['refs'] if i['ref'].lower() == canonical.lower()]
            if actual is None:
                state = '媒体库里没有这个文件'
            elif not hit:
                state = f'文件存在（{actual}），但没有卡片引用'
            elif all(i['ref'] == actual for i in hit):
                state = f'引用与文件名一致（{actual}）'
            else:
                state = f'引用与文件名大小写不一致，实际文件 {actual}'
            print(f'  {word}: {canonical} → {state}；被 {len(hit)} 张卡引用')

    return snap


# ------------------------------------------------------------
# 修复：把引用改写成媒体库里真实存在的名字
def build_plan(snap, words=()):
    """把「大小写不一致」的引用按卡片聚合成待写字段

    为什么只在字段文本里做精确替换、不重写整段 HTML：
    notesInfo 拿到的就是字段原文，整段回写会把任何非音频内容也覆盖一遍，
    将来字段里出现别的动态内容时容易出事；只替换 `[sound:...]` 这一段最安全。
    """
    targets = {anki_client.word_media_name(w).lower() for w in words} if words else None

    plan = {}   # note_id -> {'note': note, 'fields': {field: new_value}}
    mapping = {}  # old_ref -> actual
    for item in snap['case_only']:
        ref, actual = item['ref'], item['actual']
        if targets is not None and ref.lower() not in targets:
            continue
        mapping[ref] = actual

    if not mapping:
        return {}, {}

    by_id = {n['noteId']: n for n in snap['notes']}
    for item in snap['case_only']:
        ref = item['ref']
        if ref not in mapping:
            continue
        note = by_id[item['note_id']]
        field = item['field']
        old_value = note['fields'][field]['value']
        new_value = old_value.replace(f'[sound:{ref}]', f'[sound:{mapping[ref]}]')
        entry = plan.setdefault(item['note_id'], {'note': note, 'fields': {}})
        entry['fields'][field] = new_value

    return plan, mapping


def fix(words=(), apply=False):
    snap = collect(words)
    plan, mapping = build_plan(snap, words)

    if not mapping:
        scope = f'（限定词条: {", ".join(words)}）' if words else ''
        print(f'没有需要修复的引用{scope}')
        return 0

    print(f'\n修复计划: {len(mapping)} 个文件名 / {len(plan)} 张卡')
    for old, new in sorted(mapping.items()):
        count = sum(1 for i in snap['case_only'] if i['ref'] == old)
        print(f'  {old} → {new}  ({count} 处引用)')

    if not apply:
        print('\n[dry-run] 未写入。确认无误后加 --apply 执行。')
        return 0

    ok, failed = 0, []
    for note_id, entry in plan.items():
        try:
            anki_client._post('updateNoteFields', {
                'note': {'id': note_id, 'fields': entry['fields']}
            })
            ok += 1
        except RuntimeError as e:
            failed.append((note_id, e))
    print(f'\n已更新 {ok} 张卡' + (f'，失败 {len(failed)} 张' if failed else ''))
    for note_id, e in failed[:10]:
        print(f'  [FAIL] note {note_id}: {e}')

    # 写后重新采集验证：不能只看「调用没报错」，必须以 Anki 的新状态为准
    after = collect(words)
    remain = after['case_only']
    if words:
        targets = {anki_client.word_media_name(w).lower() for w in words}
        remain = [i for i in remain if i['ref'].lower() in targets]
    print(f'校验: 仍存在大小写不一致的引用 {len(remain)} 条')
    for i in remain[:10]:
        print(f'  [仍不一致] {i["ref"]}  ← note {i["note_id"]}')
    return 1 if (failed or remain) else 0


# ------------------------------------------------------------
# 容器规范化：扩展名是 .mp3、内容却是别的格式
MP3_BITRATE = 64  # kbps；单词发音用 64k 单声道足够，文件从 ~120KB 降到 ~10KB


def media_dir():
    return anki_client._post('getMediaDirPath')


def container_of(head):
    """按文件头判断真实容器；只区分实际遇到过的几种

    为什么不用扩展名：这类故障的全部意义就在于扩展名和内容不一致。
    """
    if head[:3] == b'ID3':
        return 'mp3'
    # MPEG 帧同步 + Layer III，含 MPEG2/MPEG2.5 的低码率变体（0xF3/0xE3）
    if len(head) >= 2 and head[0] == 0xFF and head[1] in (0xFB, 0xFA, 0xF3, 0xF2, 0xE3, 0xE2):
        return 'mp3'
    if head[:4] == b'RIFF' and head[8:12] == b'WAVE':
        return 'wav'
    if head[:4] == b'OggS':
        return 'ogg'
    if head[:4] == b'fLaC':
        return 'flac'
    if head[:4] == b'\x1a\x45\xdf\xa3':
        return 'webm'
    return 'unknown'


def scan_containers():
    """列出所有「扩展名 .mp3 但内容不是 mp3」的媒体文件"""
    folder = media_dir()
    rows = []
    for name in media_names('*.mp3'):
        path = os.path.join(folder, name)
        try:
            with open(path, 'rb') as f:
                head = f.read(16)
            size = os.path.getsize(path)
        except OSError:
            continue
        kind = container_of(head)
        if kind != 'mp3':
            rows.append({'name': name, 'path': path, 'container': kind, 'size': size})
    return rows


def transcode_to_mp3(src_path, dst_path):
    """用 lame 转码；必须给 lame 一个 .wav 后缀的输入

    lame 是按扩展名选解码器的：直接喂 .mp3 后缀的 WAV 数据，它会把内容当 MPEG 流
    解析，轻则报 "format changed in MP3 file"，重则吐出几百字节的垃圾 mp3。
    所以先复制成 .wav 临时文件再喂给它。
    """
    fd, tmp_wav = tempfile.mkstemp(suffix='.wav')
    os.close(fd)
    try:
        shutil.copyfile(src_path, tmp_wav)
        subprocess.run(
            ['lame', '--silent', '-m', 'm', '-b', str(MP3_BITRATE), tmp_wav, dst_path],
            check=True,
        )
    finally:
        os.unlink(tmp_wav)


def upload_media(name, path):
    with open(path, 'rb') as f:
        data = base64.b64encode(f.read()).decode('utf-8')
    anki_client._post('storeMediaFile', {'filename': name, 'data': data})


def normalize(apply=False):
    rows = scan_containers()
    if not rows:
        print('所有 .mp3 的容器都是 mp3，无需处理')
        return 0

    print(f'\n扩展名与内容不符: {len(rows)} 个')
    for row in rows:
        print(f'  {row["name"]:34s} {row["size"]:8d}B  实际={row["container"]}')

    convertible = [r for r in rows if r['container'] == 'wav']
    others = [r for r in rows if r['container'] != 'wav']
    if others:
        print(f'\n[跳过] {len(others)} 个不是 wav，需要人工决定（ogg/flac/webm/未知）')
    if not convertible:
        return 1

    if not apply:
        print(f'\n[dry-run] 将把 {len(convertible)} 个 wav 转成 {MP3_BITRATE}kbps mp3 并同名覆盖。'
              f'加 --apply 执行。')
        return 0

    backup_dir = os.path.join('repairs', time.strftime('%Y-%m-%d'))
    os.makedirs(backup_dir, exist_ok=True)

    ok, failed = 0, []
    for row in convertible:
        name, src = row['name'], row['path']
        shutil.copy2(src, os.path.join(backup_dir, name))
        fd, tmp = tempfile.mkstemp(suffix='.mp3')
        os.close(fd)
        try:
            transcode_to_mp3(src, tmp)
            with open(tmp, 'rb') as f:
                out_head = f.read(16)
            new_size = os.path.getsize(tmp)
            # 转码结果必须像话：容器对、体积合理。垃圾输出的典型症状是几百字节
            if container_of(out_head) != 'mp3' or new_size < 2000:
                raise RuntimeError(f'转码结果不可信（{new_size}B, {container_of(out_head)}）')
            upload_media(name, tmp)
            print(f'  [OK] {name:34s} {row["size"]:8d}B → {new_size:7d}B')
            ok += 1
        except (subprocess.CalledProcessError, RuntimeError) as e:
            print(f'  [FAIL] {name}: {e}')
            failed.append(name)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)

    print(f'\n已转码 {ok} 个，失败 {len(failed)} 个；原文件备份在 {backup_dir}/')

    # 写后复验：仍以磁盘真实内容为准
    remain = scan_containers()
    print(f'校验: 仍是非 mp3 容器的 {len(remain)} 个')
    for row in remain:
        print(f'  [仍不符] {row["name"]} ({row["container"]})')
    return 1 if (failed or remain) else 0


def main():
    if hasattr(sys.stdout, 'reconfigure'):
        sys.stdout.reconfigure(encoding='utf-8')

    parser = argparse.ArgumentParser(description='Anki 媒体库审计与修复（默认只读）')
    parser.add_argument('action', nargs='?', default='audit', choices=['audit', 'fix', 'format'],
                        help='audit=只读审计；fix=改写引用；format=转码非 mp3 容器（后两者默认 dry-run）')
    parser.add_argument('words', nargs='*', help='限定词条（可选；留空表示全部）')
    parser.add_argument('--apply', action='store_true', help='真正写入 Anki（不写则只打印计划）')
    args = parser.parse_args()

    if not anki_client.anki_available():
        print('Anki 未运行或 AnkiConnect 不可用（启动 Anki 后重试）')
        return 1

    if args.action == 'audit':
        audit(args.words)
        return 0
    if args.action == 'format':
        return normalize(apply=args.apply)
    return fix(args.words, apply=args.apply)


if __name__ == '__main__':
    sys.exit(main())
