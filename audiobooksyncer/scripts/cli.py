import tempfile
import warnings
from pathlib import Path

import click

from ..core import config
from ..core.chapter_locator import locate_chapters
from ..core.output_generator import get_sync_map
from ..core.text_audio_aligner import align_text_with_audio
from ..core.texts_aligner import align_texts
from ..pathstore import PathStore
from ..utils import (
    add_duration_header,
    cache,
    concat_audio_files,
    get_audio_duration,
    get_audio_files,
    has_inaccurate_duration,
    hash_files,
    is_text_plain,
    save_to_json,
    split_audio_file,
)

warnings.filterwarnings('ignore')


def _ask_to_continue(skip_confirmation):
    if skip_confirmation:
        return
    if not click.confirm('Done. Continue?', default=True):
        exit(0)


def fix_inaccurate_durations(audio_files):
    bad_files = [af for af in audio_files if has_inaccurate_duration(af)]

    if not bad_files:
        return

    print(
        f'Warning: {len(bad_files)} MP3 file(s) report a duration that does not match '
        'their actual length (usually a missing or outdated Xing/Info header), '
        'so the timings would drift:'
    )
    for af in bad_files:
        print(f'  {af.name}')

    # always ask, even with --yes, since this modifies the user's original files
    if not click.confirm(
        'Fix them in-place? (lossless remux, audio is not re-encoded)', default=True
    ):
        print(
            'Aborting. To fix a file manually, run:\n'
            '  ffmpeg -i in.mp3 -map 0 -c copy -id3v2_version 3 out.mp3'
        )
        exit(1)

    for af in bad_files:
        print(f'Fixing {af.name}')
        add_duration_header(af)
    print()


# if a file in a dir is shorter than this,
# it would be concatenated with other files
DIR_AUDIO_FILE_MIN_DURATION = 10 * 60


def concat_shorter_audio_files(audio_files, tmp_dir):
    audio_durations = {af: get_audio_duration(af) for af in audio_files}

    audio_files_to_concat = []

    for af, duration in audio_durations.items():
        if (
            len(audio_files_to_concat) == 0
            or audio_files_to_concat[-1]['duration'] >= DIR_AUDIO_FILE_MIN_DURATION
        ):
            audio_files_to_concat.append({'files': [af], 'duration': duration})
        else:
            audio_files_to_concat[-1]['files'].append(af)
            audio_files_to_concat[-1]['duration'] += duration

    if (
        len(audio_files_to_concat) > 1
        and audio_files_to_concat[-1]['duration'] < DIR_AUDIO_FILE_MIN_DURATION
    ):
        audio_files_to_concat[-2]['files'].extend(audio_files_to_concat[-1]['files'])
        audio_files_to_concat[-2]['duration'] += audio_files_to_concat[-1]['duration']
        del audio_files_to_concat[-1]

    for af in audio_files_to_concat:
        if len(af['files']) > 1:
            print(
                f'Note: some audio files are shorter than the set minimum ({DIR_AUDIO_FILE_MIN_DURATION}s), '
                'and will be concatenated'
            )
            break

    output_audio_files = []

    for af in audio_files_to_concat:
        first_file = af['files'][0]

        if len(af['files']) == 1:
            output_audio_files.append(first_file)
        else:
            output_audio_files.append(
                concat_audio_files(
                    af['files'],
                    Path(tmp_dir.name)
                    / f'{first_file.stem} - Extended{first_file.suffix}',
                )
            )

    return output_audio_files


def split_longer_files(audio_files, audio_file_max_duration_minutes, tmp_dir):
    audio_durations = {af: get_audio_duration(af) for af in audio_files}

    output_audio_files = []

    if audio_file_max_duration_minutes > 0:
        for af, duration in audio_durations.items():
            if duration > audio_file_max_duration_minutes * 60:
                print(
                    f'Note: some audio files are longer than the set maxium ({audio_file_max_duration_minutes}m), '
                    'and will be split. To disable, use `--audio-file-max-duration-minutes=0`'
                )
                break

    for af, duration in audio_durations.items():
        if (
            duration <= audio_file_max_duration_minutes * 60
            or audio_file_max_duration_minutes <= 0
        ):
            output_audio_files.append(af)
        else:
            output_audio_files.extend(
                split_audio_file(
                    af,
                    audio_file_max_duration_minutes,
                    tmp_dir.name,
                    show_progress=False,
                )
            )

    return output_audio_files


@click.command()
@click.argument(
    'src-path', type=click.Path(exists=True, dir_okay=False, path_type=Path)
)
@click.argument(
    'tgt-path', type=click.Path(exists=True, dir_okay=False, path_type=Path)
)
@click.argument('audio-path', type=click.Path(exists=True, path_type=Path))
@click.option('--audio-file-max-duration-minutes', type=int, default=60)
@click.option('--aeneas-processes', type=int)
@click.option('--aeneas-dtw-margin', type=int)
@click.option('--aeneas-global-head-length', type=float)
@click.option('--aeneas-global-tail-length', type=float)
@click.option('--yes', '-y', is_flag=True)
def main(
    src_path,
    tgt_path,
    audio_path,
    audio_file_max_duration_minutes,
    aeneas_processes,
    aeneas_dtw_margin,
    aeneas_global_head_length,
    aeneas_global_tail_length,
    yes,
):
    if aeneas_processes is not None:
        config.aeneas_processes = aeneas_processes
    if aeneas_dtw_margin is not None:
        config.aeneas_dtw_margin = aeneas_dtw_margin
    if aeneas_global_head_length is not None:
        config.aeneas_global_head_length = aeneas_global_head_length
    if aeneas_global_tail_length is not None:
        config.aeneas_global_tail_length = aeneas_global_tail_length

    if not is_text_plain(src_path):
        print(f'{src_path} is not plain text')
        exit(1)

    if not is_text_plain(tgt_path):
        print(f'{tgt_path} is not plain text')
        exit(1)

    tmp_dir = tempfile.TemporaryDirectory()

    # must run before any get_audio_duration() call (it's cached) and hash_files()
    fix_inaccurate_durations(
        get_audio_files(audio_path) if audio_path.is_dir() else [audio_path]
    )

    if audio_path.is_dir():
        audio_files = get_audio_files(audio_path)

        if len(audio_files) == 0:
            print(f'No audio files in {audio_path} directory')
            exit(1)

        audio_files = concat_shorter_audio_files(audio_files, tmp_dir)
        audio_files = split_longer_files(
            audio_files, audio_file_max_duration_minutes, tmp_dir
        )
    elif audio_file_max_duration_minutes > 0:
        print(
            'A single audio file provided, splitting it into multiple files. '
            'To disable, use `--audio-file-max-duration-minutes=0`'
        )
        audio_files = split_audio_file(
            audio_path, audio_file_max_duration_minutes, tmp_dir.name
        )
        print()
    else:
        audio_files = [audio_path]

    paths = PathStore(hash_files(src_path, tgt_path, *audio_files), audio_path)

    c_align_texts = cache(paths.aligned_texts)(align_texts)
    c_locate_chapters = cache(paths.chapter_locations)(locate_chapters)
    c_align_text_with_audio = cache(paths.aligned_audio)(align_text_with_audio)

    def ac():
        _ask_to_continue(yes)

    print(f'Saving results to {paths.results_dir}/')
    paths.results_dir.mkdir(exist_ok=True)

    print('\nSTEP 1: Aligning text and translation')
    aligned_texts = c_align_texts(src_path, tgt_path)
    src_fragments = [i['src'] for i in aligned_texts['data']]
    src_lang = aligned_texts['src_lang_code']

    ac()

    print('\nSTEP 2: Locating where each audio file starts')
    split_indexes = c_locate_chapters(src_fragments, audio_files, src_lang)

    ac()

    print('\nSTEP 3: Aligning text and audio')
    aligned_audio = c_align_text_with_audio(
        src_fragments, split_indexes, audio_files, src_lang
    )

    ac()

    print(f'\nSTEP 4: Saving result to {paths.sync_map}')
    save_to_json(get_sync_map(aligned_texts['data'], aligned_audio), paths.sync_map)
