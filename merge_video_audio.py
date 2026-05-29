"""
视频音频合并脚本
自动扫描目录，将同名的纯画面 MP4 和音频 M4A 合并为完整 MP4

特性：
- 自动检测 HE-AAC 编码，使用 WinRT MFT 解码避免失真
- 普通 AAC-LC 音频直接 copy 合并，速度快无损
- 合并后覆盖原 MP4，自动删除原 M4A
- 支持批量处理
- 支持中文路径

用法：
  python merge_video_audio.py <目录路径>
  python merge_video_audio.py <目录路径> --output <输出目录>
  python merge_video_audio.py <目录路径> --force-reencode  # 强制重新编码所有音频

示例：
  python merge_video_audio.py "G:/source/全能视频下载器"
"""

import os
import sys
import argparse
import subprocess
import asyncio


def is_he_aac(filepath):
    """检测音频文件是否为 HE-AAC 编码（通过解析 MP4 esds box 的 AudioSpecificConfig）

    ffprobe 无法可靠检测 HE-AAC（profile 始终显示 LC），
    需要直接解析 MP4 文件中的 esds box，读取 audioObjectType：
      2 = AAC-LC, 5 = HE-AAC (SBR), 29 = HE-AACv2 (PS+SBR)
    """
    try:
        with open(filepath, 'rb') as f:
            data = f.read()

        # 搜索 'esds' box
        esds_pos = data.find(b'esds')
        if esds_pos < 0:
            return False

        # 在 esds box 中搜索 tag 0x05 (DecoderSpecificInfo)
        esds_start = esds_pos + 4
        tag_pos = data.find(b'\x05', esds_start, esds_start + 100)
        if tag_pos < 0:
            return False

        # 读取 tag 长度（变长编码）
        pos = tag_pos + 1
        for _ in range(4):
            b = data[pos]
            pos += 1
            if not (b & 0x80):
                break

        # 解析 AudioSpecificConfig 第一个字节
        # audioObjectType 占前 5 bit
        asc_first_byte = data[pos]
        audio_object_type = asc_first_byte >> 3

        # audioObjectType 5 = HE-AAC (SBR), 29 = HE-AACv2 (PS + SBR)
        return audio_object_type in (5, 29)

    except Exception:
        # 解析失败时回退到 ffprobe
        try:
            r = subprocess.run(
                ['ffprobe', '-v', 'quiet',
                 '-show_entries', 'stream=codec_name,profile',
                 '-select_streams', 'a:0',
                 '-of', 'default=noprint_wrappers=1',
                 filepath],
                capture_output=True, text=True, errors='replace', timeout=10
            )
            output = r.stdout.lower()
            return 'sbr' in output or 'he-aac' in output
        except Exception:
            return False


def get_audio_info(filepath):
    """获取音频文件信息"""
    try:
        r = subprocess.run(
            ['ffprobe', '-v', 'quiet',
             '-show_entries', 'stream=codec_name,profile,bit_rate,sample_rate,channels',
             '-select_streams', 'a:0',
             '-of', 'default=noprint_wrappers=1',
             filepath],
            capture_output=True, text=True, errors='replace', timeout=10
        )
        return r.stdout.strip()
    except Exception:
        return "unknown"


def get_video_duration(filepath):
    """获取视频时长（秒）"""
    try:
        r = subprocess.run(
            ['ffprobe', '-v', 'quiet',
             '-show_entries', 'format=duration',
             '-of', 'default=noprint_wrappers=1:nokey=1',
             filepath],
            capture_output=True, text=True, errors='replace', timeout=10
        )
        return float(r.stdout.strip())
    except Exception:
        return 0


async def transcode_audio_with_winrt(input_path, output_path):
    """使用 WinRT MediaTranscoder 将 HE-AAC 解码为 WAV（避免 FFmpeg 解码 bug）"""
    from winsdk.windows.media.transcoding import MediaTranscoder
    from winsdk.windows.media.mediaproperties import MediaEncodingProfile, AudioEncodingQuality
    from winsdk.windows.storage import StorageFile, StorageFolder, CreationCollisionOption

    src_file = await StorageFile.get_file_from_path_async(os.path.abspath(input_path))

    output_dir = os.path.dirname(output_path)
    output_name = os.path.basename(output_path)

    folder = await StorageFolder.get_folder_from_path_async(os.path.abspath(output_dir))
    dst_file = await folder.create_file_async(output_name, CreationCollisionOption.REPLACE_EXISTING)

    profile = MediaEncodingProfile.create_wav(AudioEncodingQuality.HIGH)

    transcoder = MediaTranscoder()
    prepare_result = await transcoder.prepare_file_transcode_async(src_file, dst_file, profile)

    if not prepare_result.can_transcode:
        raise RuntimeError(f"WinRT 转码失败: {prepare_result.failure_reason}")

    await prepare_result.transcode_async()
    return dst_file.path


def reencode_wav_to_aac(wav_path, output_path, bitrate='192k'):
    """将 WAV 文件编码为 AAC-LC (使用 aac_mf 编码器)"""
    cmd = [
        'ffmpeg', '-y',
        '-i', wav_path,
        '-c:a', 'aac_mf',
        '-b:a', bitrate,
        '-movflags', '+faststart',
        output_path
    ]
    r = subprocess.run(cmd, capture_output=True, text=True, errors='replace', timeout=120)
    if r.returncode != 0:
        # aac_mf 失败则回退到 ffmpeg 内置编码器
        cmd_fallback = [
            'ffmpeg', '-y',
            '-i', wav_path,
            '-c:a', 'aac',
            '-b:a', bitrate,
            '-movflags', '+faststart',
            output_path
        ]
        r2 = subprocess.run(cmd_fallback, capture_output=True, text=True, errors='replace', timeout=120)
        if r2.returncode != 0:
            raise RuntimeError(f"AAC 编码失败: {r2.stderr[-300:]}")
    return output_path


def merge_copy(video_path, audio_path, output_path):
    """直接复制流合并（无损，速度快）"""
    cmd = [
        'ffmpeg', '-y',
        '-i', video_path,
        '-i', audio_path,
        '-c', 'copy',
        '-movflags', '+faststart',
        output_path
    ]
    r = subprocess.run(cmd, capture_output=True, text=True, errors='replace', timeout=120)
    if r.returncode != 0:
        raise RuntimeError(f"合并失败: {r.stderr[-300:]}")
    return output_path


def merge_with_reencode(video_path, audio_path, output_path):
    """重新编码音频后合并（用于 HE-AAC 等问题编码）"""
    import tempfile

    temp_dir = os.path.dirname(output_path)
    base_name = os.path.splitext(os.path.basename(output_path))[0]

    # 第一步：用 WinRT 解码 HE-AAC → WAV
    wav_path = os.path.join(temp_dir, base_name + '_temp.wav')
    m4a_path = os.path.join(temp_dir, base_name + '_temp.m4a')

    try:
        print(f"    [1/3] WinRT MFT 解码 HE-AAC → WAV...")
        asyncio.run(transcode_audio_with_winrt(audio_path, wav_path))

        print(f"    [2/3] 编码 WAV → AAC-LC...")
        reencode_wav_to_aac(wav_path, m4a_path)

        print(f"    [3/3] 合并视频 + 音频...")
        merge_copy(video_path, m4a_path, output_path)

    finally:
        # 清理临时文件
        for temp_file in [wav_path, m4a_path]:
            if os.path.exists(temp_file):
                try:
                    os.remove(temp_file)
                except OSError:
                    pass

    return output_path


def find_pairs(directory):
    """扫描目录，找到同名的 MP4 + M4A 文件对"""
    files = os.listdir(directory)

    # 建立 mp4 和 m4a 的映射（去掉扩展名后匹配）
    mp4_files = {}
    m4a_files = {}

    for f in files:
        name, ext = os.path.splitext(f)
        ext = ext.lower()
        full_path = os.path.join(directory, f)

        if ext == '.mp4':
            if name not in mp4_files:
                mp4_files[name] = full_path
        elif ext == '.m4a':
            if name not in m4a_files:
                m4a_files[name] = full_path

    # 找到匹配的对
    pairs = []
    for name in sorted(mp4_files.keys()):
        if name in m4a_files:
            pairs.append({
                'name': name,
                'video': mp4_files[name],
                'audio': m4a_files[name],
            })

    return pairs


def main():
    parser = argparse.ArgumentParser(
        description='合并同名 MP4 视频和 M4A 音频文件',
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
示例：
  python merge_video_audio.py "G:/source/全能视频下载器"
  python merge_video_audio.py "D:/videos" --output "D:/output"
  python merge_video_audio.py "D:/videos" --force-reencode
        """
    )
    parser.add_argument('directory', help='包含 MP4 和 M4A 文件的目录')
    parser.add_argument('--output', '-o', help='输出目录（默认为原目录）')
    parser.add_argument('--force-reencode', action='store_true',
                        help='强制重新编码所有音频（即使不是 HE-AAC）')
    parser.add_argument('--bitrate', '-b', default='192k',
                        help='重新编码时的音频比特率（默认 192k）')
    parser.add_argument('--dry-run', action='store_true',
                        help='仅显示将要执行的操作，不实际执行')

    args = parser.parse_args()

    if not os.path.isdir(args.directory):
        print(f"错误：目录不存在 - {args.directory}")
        sys.exit(1)

    output_dir = args.output or args.directory
    if not os.path.isdir(output_dir):
        os.makedirs(output_dir, exist_ok=True)

    # 找到文件对
    pairs = find_pairs(args.directory)

    if not pairs:
        print("未找到匹配的 MP4 + M4A 文件对")
        sys.exit(0)

    print(f"找到 {len(pairs)} 对文件：\n")

    # 分析每对文件
    tasks = []
    for i, pair in enumerate(pairs, 1):
        name = pair['name']
        video = pair['video']
        audio = pair['audio']
        # 输出直接覆盖原 MP4 文件
        output_path = os.path.join(output_dir, name + '.mp4')

        he_aac = is_he_aac(audio)
        audio_info = get_audio_info(audio)
        need_reencode = args.force_reencode or he_aac

        # 检查是否已存在
        exists = os.path.exists(output_path)

        print(f"  [{i}/{len(pairs)}] {name}")
        print(f"    视频: {os.path.basename(video)}")
        print(f"    音频: {os.path.basename(audio)} ({'HE-AAC ⚠️' if he_aac else 'AAC-LC ✓'})")
        if need_reencode:
            print(f"    方式: 重新编码（WinRT MFT 解码 → AAC-LC）")
        else:
            print(f"    方式: 直接合并（无损 copy）")
        if exists:
            print(f"    ⚠️  输出已存在，将覆盖")
        print()

        tasks.append({
            'name': name,
            'video': video,
            'audio': audio,
            'output': output_path,
            'need_reencode': need_reencode,
            'exists': exists,
        })

    if args.dry_run:
        print("--- dry-run 模式，不执行实际操作 ---")
        return

    # 执行合并
    success = 0
    failed = 0

    for i, task in enumerate(tasks, 1):
        name = task['name']
        print(f"[{i}/{len(tasks)}] 处理: {name}")

        # 使用临时文件输出，避免 ffmpeg 同时读写同一文件
        final_output = task['output']
        temp_output = os.path.splitext(final_output)[0] + '_temp_merged.mp4'

        try:
            if task['need_reencode']:
                merge_with_reencode(task['video'], task['audio'], temp_output)
            else:
                merge_copy(task['video'], task['audio'], temp_output)

            # 合并成功：替换原 MP4
            if os.path.exists(final_output):
                os.remove(final_output)
            os.rename(temp_output, final_output)

            size_mb = os.path.getsize(final_output) / 1024 / 1024
            print(f"    ✓ 完成: {os.path.basename(final_output)} ({size_mb:.2f} MB)")

            # 删除原 M4A 文件
            try:
                os.remove(task['audio'])
                print(f"    ✓ 已删除: {os.path.basename(task['audio'])}")
            except OSError as e:
                print(f"    ⚠️ 删除 M4A 失败: {e}")

            success += 1

        except Exception as e:
            # 清理临时文件
            if os.path.exists(temp_output):
                try:
                    os.remove(temp_output)
                except OSError:
                    pass
            print(f"    ✗ 失败: {e}")
            failed += 1

    print(f"\n完成！成功 {success}，失败 {failed}")


if __name__ == '__main__':
    main()
