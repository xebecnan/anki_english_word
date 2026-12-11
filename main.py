# coding: utf-8
"""CLI 入口与流程编排

流程拆成两个独立阶段（见 docs/adr/0001-准备与导入两阶段拆分.md）：
- 准备（prepare.py）：无需 Anki，词条级并发，产出 new_info 中间产物
- 导入（import_cards.py）：需要 Anki，纯搬运（上传音频 + addNote + 归档）

默认「一条龙」：先准备（已就绪的自动跳过），再探测 Anki——在线则导入，
离线则提示就绪词条数后以退出码 0 结束。准备与导入由此彻底解耦：
空闲时跑一次（Anki 关着）只做准备，课用时再跑一次（Anki 开着）
准备秒过、直接批量导入。

本模块只剩三类东西：维护命令（-s/-S/-r，围绕发音与 Anki 媒体库）、
CLI 参数定义、阶段编排。业务逻辑都在 prepare / import_cards。
"""
import argparse
import os
import sys

# 命令行入口（anki-english-word.exe）走 pip editable 安装的静态模块映射，
# 安装后新增的同级模块（prepare/anki_client 等）不在映射里会 ModuleNotFoundError；
# 把本文件所在目录（项目根）插到 sys.path 最前，保证无论入口怎么启动都能找到同级模块
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import anki_client
import import_cards
import prepare


# ------------------------------------------------------------
# 维护命令：发音相关（-s 只碰本地，-S / -r 需要 Anki）
def fetch_sounds_for_cards(force, use_google_sound):
    """只下载发音（准备子集，不连 Anki）"""
    wordlist = prepare.get_word_list()
    n = len(wordlist)
    finished = 0
    failed = []
    skipped = []
    for i, (word, _word_type, word_lang) in enumerate(wordlist):
        print(f'{i+1} / {n}: {word}')
        if not force and prepare.mp3_exist_for_word(word):
            print(f'SKIP: already have sound: {word}')
            skipped.append(word)
            finished += 1
            continue

        prepare.download_mp3_for_word(word, word_lang, use_google_sound)

        if prepare.mp3_exist_for_word(word):
            finished += 1
        else:
            failed.append(word)
    print(f'FINISHED: {finished} / {n}')
    if failed:
        print('NO-SOUND: ', '\n'.join(failed))
    if skipped:
        print('SKIPPED: ', '\n'.join(skipped))


def fetch_and_store_sounds(force, use_google_sound):
    """下载发音并直接传进 Anki 媒体库（维护命令，需要 Anki 在线）"""
    wordlist = prepare.get_word_list()
    n = len(wordlist)
    finished = 0
    failed = []
    skipped = []
    for i, (word, _word_type, word_lang) in enumerate(wordlist):
        print(f'{i+1} / {n}: {word}')
        if not force and anki_client.media_file_exist(anki_client.word_media_name(word)):
            print(f'[SKIP] no need to fetch sound: {word}')
            skipped.append(word)
            finished += 1
            continue

        prepare.download_mp3_for_word(word, word_lang, use_google_sound)
        if not prepare.mp3_exist_for_word(word):
            print(f'[FAIL] download mp3 failed: {word}')
            failed.append(word)
            continue

        try:
            audio_name = anki_client.upload_mp3_file(prepare.get_mp3_path_for_word(word))
        except Exception as e:
            print(f'[FAIL] upload failed: {word} ({e})')
            failed.append(word)
            continue

        print(f'[DONE] {audio_name}')
        finished += 1
    print(f'FINISHED: {finished} / {n}')
    if failed:
        print('NO-SOUND: ', '\n'.join(failed))
    if skipped:
        print('SKIPPED: ', '\n'.join(skipped))


def refetch_sound_for_word(word, use_youdao):
    """重取指定单词的发音，并覆盖 Anki 媒体库中的旧文件

    为什么不用 -S 流程改改参数实现：
    - -S 按 wordlist.yaml 全量处理，无法只针对单个单词
    - -S 固定上传为 _eauto_ 前缀名，而旧版脚本生成的卡片引用的是
      无前缀的 <word>.mp3，同名覆盖不了旧卡，还会留下孤儿文件
    所以这里先探测 Anki 里实际存在的文件名（即卡片正在引用的），
    以同名覆盖上传，卡片无需重建即可生效
    """
    word = word.strip()
    # 从 wordlist 查语言（含辨析组）；查不到按英语处理，gTTS 的 lang 参数需要它
    lang = prepare.find_word_lang(word)

    # 探测 Anki 媒体库里已有的文件名（新旧两种命名都可能）
    # 必须大小写不敏感地匹配：历史文件里还有大量 `_EAUTO_` 大写前缀的存量
    # （见 docs/adr/0002），严格按候选名探测会漏掉它们，结果是「同名覆盖」落空，
    # 卡片仍旧引用旧音频，看起来就像命令跑成功但发音没变。
    basename = os.path.basename(prepare.get_mp3_path_for_word(word))
    candidates = [anki_client.word_media_name(word), basename]
    existing = anki_client._post('getMediaFilesNames', {'pattern': '*'}) or []
    actual_by_lower = {name.lower(): name for name in existing}
    targets = [actual_by_lower[c.lower()] for c in candidates if c.lower() in actual_by_lower]
    if targets:
        print(f'Anki 中已有该单词的音频: {targets}，将以同名覆盖')
    else:
        # 没找到：可能是单词还没添加过，或卡片引用了其他文件名。
        # 仍按当前代码的命名规范上传，但明确提示用户核对
        targets = [anki_client.word_media_name(word)]
        print(f'警告: Anki 媒体库中未找到 {word} 的音频，将上传为 {targets[0]}（请确认卡片是否引用此文件名）')

    # 重新下载发音；需要修复发音时多数是有道 TTS 念错，所以默认 gTTS
    prepare.download_mp3_for_word(word, lang, use_google_sound=not use_youdao)
    if not prepare.mp3_exist_for_word(word):
        print(f'[FAIL] 下载发音失败: {word}')
        return

    for name in targets:
        try:
            anki_client.upload_mp3_file(prepare.get_mp3_path_for_word(word), filename=name)
            print(f'[DONE] 已覆盖上传: {name}')
        except Exception as e:
            print(f'[FAIL] 上传失败: {name} ({e})')

    # 本地文件只是上传的中转，传完即删，与 add 流程的 mark_as_added 行为一致
    mp3_path = prepare.get_mp3_path_for_word(word)
    if os.path.exists(mp3_path):
        os.unlink(mp3_path)
    print('完成。Anki 同步后其他设备生效')


def run_prepare(force, use_google_sound, workers, want_sound=True, compare_only=False):
    """准备阶段编排；失败名单直接来自 prepare_all"""
    return prepare.prepare_all(force=force, use_google_sound=use_google_sound,
                               workers=workers, want_sound=want_sound,
                               compare_only=compare_only)


def main():
    parser = argparse.ArgumentParser(
        description='Anki 英语单词卡片生成器（准备/导入两阶段，见 docs/adr/0001）')
    parser.add_argument('-f', '--force', action='store_true', help='force to re-fetch info and sound')
    parser.add_argument('-s', '--sound-only', action='store_true', help='fetch sound only（仅本地下载，不连 Anki）')
    parser.add_argument('-S', '--store-sound', action='store_true', help='fetch and store sound（需要 Anki）')
    parser.add_argument('-g', '--google-sound', action='store_true', help='fetch sound from google')
    parser.add_argument('-i', '--info-only', action='store_true', help='fetch info only（只取释义并构卡，不下载发音）')
    parser.add_argument('-c', '--compare', action='store_true', help='只处理辨析组（一条龙：准备+导入）')
    parser.add_argument('-r', '--refetch-sound', metavar='WORD',
                        help='重新获取指定单词的发音并覆盖 Anki 媒体（默认 gTTS，用于修复念错的发音）')
    parser.add_argument('--youdao', action='store_true',
                        help='配合 -r 使用有道发音（默认 gTTS）')
    parser.add_argument('--prepare', action='store_true',
                        help='只运行准备阶段（不探测 Anki，空闲时跑这个）')
    parser.add_argument('--import', dest='do_import', action='store_true',
                        help='只导入已就绪词条（需要 Anki 在线）')
    parser.add_argument('--workers', type=int, default=None,
                        help='准备阶段并发数（默认取 config prepare.workers，缺省 4）')
    args = parser.parse_args()

    force = args.force
    use_google_sound = args.google_sound
    workers = args.workers or prepare.get_configured_workers()

    # 维护命令：语义与两阶段拆分无关，直接执行并返回
    if args.refetch_sound:
        refetch_sound_for_word(args.refetch_sound, use_youdao=args.youdao)
        return
    if args.store_sound:
        fetch_and_store_sounds(force, use_google_sound)
        return
    if args.sound_only:
        fetch_sounds_for_cards(force, use_google_sound)
        return

    # 显式 --import：只导入不准备；Anki 不可用对显式导入而言是错误
    if args.do_import:
        if not anki_client.anki_available():
            print('Anki 未运行或 AnkiConnect 不可用，无法导入（启动 Anki 后重试）')
            sys.exit(1)
        import_cards.import_all(groups_only=args.compare)
        return

    # 准备阶段：默认一条龙、--prepare、-c 都要先准备
    # -i 是准备子集（只取释义+构卡，不下载发音）
    want_sound = not args.info_only
    failed = run_prepare(force, use_google_sound, workers,
                         want_sound=want_sound, compare_only=args.compare)

    # --prepare 到此为止：空闲场景不需要探测 Anki
    if args.prepare:
        return

    # 导入阶段：Anki 在线才导入；离线是正常状态（退出码 0），提示就绪数
    if anki_client.anki_available():
        import_cards.import_all(groups_only=args.compare)
    else:
        print('\nAnki 未运行，跳过导入。')
        import_cards.print_ready_summary()


if __name__ == '__main__':
    main()
