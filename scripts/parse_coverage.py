import re
import os
import sys
import logging
import argparse
import fnmatch
import json

# 设置日志配置
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(filename)s - line %(lineno)d - %(levelname)s - %(message)s'
)

def merge_coverage_files(output_path, *coverage_files):
    """合并多个coverage.out文件，代码块只要在一个文件中命中就算命中，并计算覆盖率"""

    merged_coverage = {}
    total_blocks = 0  # 使用计数器来避免重复计数
    covered_blocks = 0
    
    for coverage_file in coverage_files:
        try:
            with open(coverage_file, 'r') as cov_file:
                for line in cov_file:
                    
                    if line.startswith('mode:'):
                        continue
                    
                    parts = line.split(':')
                    if len(parts) < 2:
                        continue
                    
                    file_name = parts[0]
                    line_info_and_counts = parts[1].split()
                    line_info = line_info_and_counts[0]
                    block_size = line_info_and_counts[1]
                    executed_count = int(line_info_and_counts[-1])  # 提取最后一个字段作为 executed_count
                    
                    # 使用文件名和行信息作为唯一键
                    key = (file_name, line_info, block_size)
                    
                    # 确保每个代码块只计数一次
                    if key not in merged_coverage:
                        merged_coverage[key] = 1 if executed_count>0 else 0
                        total_blocks += 1
                        if executed_count > 0:
                            covered_blocks += 1
                    else:
                        if executed_count > 0 and merged_coverage[key] == 0:
                            merged_coverage[key] = 1
                            covered_blocks += 1
        
        except Exception as e:
            logging.error(f"Error reading coverage file {coverage_file}: {e}")
            raise

    # 计算覆盖率
    coverage_percentage = (covered_blocks / total_blocks) if total_blocks > 0 else 0
    logging.info(f"Total code blocks: {total_blocks}, Covered blocks: {covered_blocks}, Coverage: {coverage_percentage:.2%}")

    # 将合并后的结果写入输出文件
    try:
        with open(output_path, 'w') as out_file:
            out_file.write('mode: set\n')
            for key, executed_count in merged_coverage.items():
                file_name, line_info, block_size = key
                out_file.write(f'{file_name}:{line_info} {block_size} {executed_count}\n')  # `0` can be the default number for ignored value
    except Exception as e:
        logging.error(f"Error writing merged coverage file: {e}")
        raise

    logging.info(f"Successfully merged coverage files into {output_path}")
    
    return total_blocks, covered_blocks, coverage_percentage

def parse_diff(diff_path, ignore_path):
    """解析diff文件，获取新增和修改的行号和列范围，仅处理 .go 文件"""
    logging.info(f"Starting to parse diff file: {diff_path}")
    modified_lines = {}

    logging.info(f"load skip files: {ignore_path}")
    ignore_patterns, include_patterns = parse_ignore_file(ignore_path)
    current_file = None
    current_line_number = None

    try:
        # Git uses LF to delimit patch records, including when forced-text
        # hunks contain arbitrary bytes from test fixtures.
        with open(diff_path, encoding='utf-8', errors='surrogateescape', newline='\n') as diff_file:
            for line in diff_file:
                if line.startswith('diff --git '):
                    current_file = None
                    current_line_number = None
                elif current_line_number is None and line.startswith('+++ b/'):
                    current_file = normalize_path(line[6:].strip(), '')
                    if should_ignore(current_file, ignore_patterns, include_patterns):
                        current_file = None
                        continue
                    logging.info(f"Processing file: {current_file}")
                
                elif line.startswith('@@ ') and current_file:
                    # 解析 @@ 行，获取新文件的起始行号
                    match = re.match(r'@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@', line)
                    if match:
                        current_line_number = int(match.group(1))  # 新增代码块的起始行号
                        logging.info(f"New file starting line number: {current_line_number}")
                
                elif line.startswith('+') and current_file:
                    # 处理新增和修改的行，确保它是有效代码
                    if current_line_number is not None:
                        # 获取当前行内容
                        new_line = line[1:]
                        
                        # 计算第一个和最后一个有效代码字符的位置
                        stripped_line = new_line.strip()
                        if stripped_line:
                            first_non_space = new_line.index(stripped_line[0]) + 1
                            last_non_space = new_line.rindex(stripped_line[-1]) + 1

                            # 校正列号，忽略行首的结构符号和无效代码部分
                            while first_non_space <= last_non_space and not is_valid_code_segment(new_line[first_non_space - 1]):
                                first_non_space += 1

                            while last_non_space >= first_non_space and not is_valid_code_segment(new_line[last_non_space - 1]):
                                last_non_space -= 1
                            
                            # 只有在确实有有效代码的情况下才记录
                            if first_non_space <= last_non_space:
                                modified_lines.setdefault(current_file, []).append(
                                    (current_line_number, first_non_space, last_non_space)
                                )

                        current_line_number += 1
                
                elif line.startswith(' ') and current_line_number is not None:
                    # Only context and additions consume new-file lines.
                    current_line_number += 1
    except Exception as e:
        logging.error(f"Error parsing diff file: {e}")
        raise
    return modified_lines

def get_modified_columns(old_line, new_line):
    """快速获取行内的修改列号"""
    min_len = min(len(old_line), len(new_line))
    modified_columns = []

    # 查找修改的列号
    for i in range(min_len):
        if old_line[i] != new_line[i]:
            modified_columns.append(i + 1)
    
    # 如果新行更长，补充剩余部分的列号
    if len(new_line) > min_len:
        modified_columns.extend(range(min_len + 1, len(new_line) + 1))
    
    return modified_columns

def parse_coverage_and_generate_report(coverage_path, modified_lines, output_path='pr_coverage.out', count_by_line=False):
    """解析coverage.out文件，计算覆盖率并生成覆盖率报告
    
    Args:
        count_by_line: True=按行计数, False=按块计数(默认)
    """
    if count_by_line:
        return _parse_coverage_by_line(coverage_path, modified_lines, output_path)
    
    # 原有逻辑：按块计数
    logging.info(f"Starting to parse coverage file: {coverage_path}")
    total_modified_blocks = 0
    covered_blocks = set()
    seen_blocks = set()  # 用于跟踪已经处理过的代码块范围

    logging.debug(f"[modified_lines]{modified_lines}")

    try:
        with open(output_path, 'w') as pr_cov_file:
            pr_cov_file.write('mode: set\n')

            with open(coverage_path, 'r') as cov_file:
                for line in cov_file:
                    if line.startswith('mode:'):
                        continue

                    parts = line.split(':')
                    if len(parts) < 2:
                        continue

                    file_name = normalize_path(parts[0])
                    line_info = parts[1].split()[0]
                    executed_count = int(parts[1].split()[-1])

                    # 处理行范围
                    line_range = line_info.split(',')
                    if len(line_range) != 2:
                        logging.warning(f"Unexpected line range format: {line_info}")
                        continue

                    try:
                        start_line = int(line_range[0].split('.')[0])
                        end_line = int(line_range[1].split('.')[0])
                        start_column = int(line_range[0].split('.')[1])
                        end_column = int(line_range[1].split('.')[1])
                    except ValueError as e:
                        logging.warning(f"Error parsing line range in coverage file: {e}")
                        continue

                    if (file_name, (start_line, end_line, start_column, end_column)) in seen_blocks:
                        continue

                    seen_blocks.add((file_name, (start_line, end_line, start_column, end_column)))

                    if file_name in modified_lines:
                        for modified_line, mincol, maxcol in modified_lines[file_name]:
                            # 判断是否在行范围内
                            if start_line < modified_line < end_line:
                                # 整行被覆盖，无需检查列号
                                if line not in covered_blocks:
                                    total_modified_blocks += 1
                                if executed_count > 0:
                                    covered_blocks.add(line)
                                pr_cov_file.write(line)
                                break
                            # 检查边界行的列号范围
                            elif modified_line == start_line and modified_line == end_line:
                                if not (mincol > end_column or maxcol < start_column):
                                    if line not in covered_blocks:
                                        total_modified_blocks += 1
                                    if executed_count > 0:
                                        covered_blocks.add(line)
                                    pr_cov_file.write(line)
                                    break
                            elif modified_line == start_line and modified_line != end_line:
                                if start_column < maxcol:
                                    if line not in covered_blocks:
                                        total_modified_blocks += 1
                                    if executed_count > 0:
                                        covered_blocks.add(line)
                                    pr_cov_file.write(line)
                                    break
                            elif modified_line == end_line and modified_line != start_line:
                                if end_column > mincol:
                                    if line not in covered_blocks:
                                        total_modified_blocks += 1
                                    if executed_count > 0:
                                        covered_blocks.add(line)
                                    pr_cov_file.write(line)
                                    break
                    
    except Exception as e:
        logging.error(f"Error parsing coverage file or generating report: {e}")
        raise

    logging.debug(f"[covered_lines][{total_modified_blocks}]"+'\n'.join(covered_blocks))

    coverage_percentage = (len(covered_blocks) / total_modified_blocks) if total_modified_blocks > 0 else 1   
    return total_modified_blocks, len(covered_blocks), coverage_percentage

def normalize_path(path, prefix='github.com/matrixorigin/matrixone/'):
    """移除特定前缀，规范化路径"""
    if path.startswith(prefix):
        return path[len(prefix):]
    return os.path.normpath(path)

def diff_coverage(diff_path, coverage_path, output_path='pr_coverage.out', ignore_path='.ignore', count_by_line=False):
    try:
        # 解析diff文件，获取修改和新增的行号
        modified_lines = parse_diff(diff_path, ignore_path)
        logging.debug(f"[modified_lines]{modified_lines}")

        if len(modified_lines) == 0:
            logging.info("No go file changes")
            return 0,0,1

        # 解析coverage.out文件，计算覆盖率并生成覆盖率报告
        total_modified_lines, covered_modified_lines, coverage_percentage = parse_coverage_and_generate_report(coverage_path, modified_lines, output_path, count_by_line)

        
        # 输出结果
        logging.info(f"PR Coverage Report Generated: {output_path}")
        return total_modified_lines, covered_modified_lines, coverage_percentage

    except Exception as e:
        logging.error(f"An error occurred during the process: {e}")
        raise

def is_valid_code_segment(segment):
    """判断一个代码片段是否包含有效的代码（忽略结构符号、关键字和空白）"""
    stripped_segment = segment.strip()
    # 忽略单独的结构符号、关键字、控制语句等
    if stripped_segment in {'{', '}', '(', ')', 'else', 'if', 'for', 'while', 'switch', 'case', 'default'}:
        return False
    # 忽略空白行和注释行
    if not stripped_segment or stripped_segment.startswith("//") or stripped_segment.startswith("#"):
        return False
    return True

def parse_ignore_file(ignore_file_path):
    ignore_patterns = []
    include_patterns = []

    try:
        with open(ignore_file_path, "r")as f:
            ignore_file_content = f.read()
    except Exception as e:
        logging.error(f"Error reading ignore file {ignore_file_path}: {e}")
        raise

    lines = ignore_file_content.splitlines()
    for line in lines:
        line = line.strip()
        if not line or line.startswith('#'):
            continue
        if line.startswith('!'):
            include_patterns.append(line[1:])
        else:
            ignore_patterns.append(line)

    return ignore_patterns, include_patterns

def should_ignore(filename, ignore_patterns, include_patterns):
    for pattern in include_patterns:
        if _matches_pattern(filename, pattern):
            for pattern in ignore_patterns:
                if _matches_pattern(filename, pattern):
                    logging.info(f"Ignoring file: {filename} -- due to ignore pattern {pattern}")
                    return True
            return False
    logging.info(f"Ignoring file: {filename} -- don`t match include patterns")
    return True

def _matches_pattern(filename, pattern):
    regex = re.compile(fnmatch.translate(pattern))
    return regex.match(filename) is not None

def parse_file_coverage(minimal_coverage,file='./pr_coverage.out'):
    try:
        exec_dict=dict()
        not_exec_dict=dict()
        with open(file, 'r') as f:
            for line in f:
                if line.startswith('mode:'):
                    continue
                parts=line.split(':')
                if len(parts) < 2:
                    continue
                file_name = normalize_path(parts[0])
                if not exec_dict.get(file_name):
                    exec_dict[file_name]=0
                    not_exec_dict[file_name]=0
                exec_status=int(parts[1].split()[-1])
                if exec_status > 0:
                    exec_dict[file_name]+=1
                else:
                    not_exec_dict[file_name]+=1
        if len(exec_dict) != len(not_exec_dict):
            logging.error("exec_dict and not_exec_dict length not match")
            return
        for i in exec_dict.keys():
            coverage = exec_dict[i] / (exec_dict[i] + not_exec_dict[i]) * 100
            if coverage <= minimal_coverage*100:
                logging.warning(f"filename:{i} ,coverage {coverage}% is blow or equal {minimal_coverage}%")
                continue
            logging.info(f"filename:{i},  coverage:{coverage}%")

    except Exception as e:
        logging.error(f"An error parse_file_coverage: {e}")


def _parse_coverage_by_line(coverage_path, modified_lines, output_path):
    """按行计数的覆盖率计算"""
    logging.info(f"Starting to parse coverage file (by line): {coverage_path}")
    
    # 解析 coverage 文件，构建块列表
    coverage_blocks = []
    seen_blocks = set()
    
    with open(coverage_path, 'r') as cov_file:
        for line in cov_file:
            if line.startswith('mode:'):
                continue
            parts = line.split(':')
            if len(parts) < 2:
                continue
            
            file_name = normalize_path(parts[0])
            line_info = parts[1].split()[0]
            executed_count = int(parts[1].split()[-1])
            
            line_range = line_info.split(',')
            if len(line_range) != 2:
                continue
            
            try:
                start_line = int(line_range[0].split('.')[0])
                end_line = int(line_range[1].split('.')[0])
                start_col = int(line_range[0].split('.')[1])
                end_col = int(line_range[1].split('.')[1])
            except ValueError:
                continue
            
            block_key = (file_name, start_line, end_line, start_col, end_col)
            if block_key in seen_blocks:
                continue
            seen_blocks.add(block_key)
            
            coverage_blocks.append({
                'file': file_name,
                'start_line': start_line, 'end_line': end_line,
                'start_col': start_col, 'end_col': end_col,
                'executed': executed_count > 0,
                'raw_line': line,
            })
    
    # 按行统计
    total_lines = 0
    covered_lines = 0
    matched_raw_lines = set()
    
    for file_name, lines in modified_lines.items():
        for modified_line, mincol, maxcol in lines:
            for block in coverage_blocks:
                if block['file'] != file_name:
                    continue
                if _line_matches_block(modified_line, mincol, maxcol, block):
                    total_lines += 1
                    if block['executed']:
                        covered_lines += 1
                    matched_raw_lines.add(block['raw_line'])
                    break
    
    # 写入输出文件
    with open(output_path, 'w') as f:
        f.write('mode: set\n')
        for line in matched_raw_lines:
            f.write(line)
    
    coverage_pct = (covered_lines / total_lines) if total_lines > 0 else 1
    logging.info(f"Line-based coverage: {covered_lines}/{total_lines} = {coverage_pct:.2%}")
    return total_lines, covered_lines, coverage_pct


def _line_matches_block(line_num, mincol, maxcol, block):
    """判断修改行是否在 coverage 块范围内"""
    start_line, end_line = block['start_line'], block['end_line']
    start_col, end_col = block['start_col'], block['end_col']
    
    if start_line < line_num < end_line:
        return True
    if line_num == start_line == end_line:
        return not (mincol > end_col or maxcol < start_col)
    if line_num == start_line:
        return maxcol >= start_col
    if line_num == end_line:
        return mincol <= end_col
    return False


def write_coverage_summary(
    output_path,
    total_blocks,
    covered_blocks,
    overall_coverage,
    total_modified_lines,
    covered_modified_lines,
    pr_coverage,
    minimal_coverage,
    has_go_changes=None,
):
    """Write the coverage gate result before the caller enforces the threshold."""
    if has_go_changes is None:
        has_go_changes = total_modified_lines > 0
    summary = {
        "schema_version": 1,
        "total_blocks": total_blocks,
        "covered_blocks": covered_blocks,
        "overall_coverage": overall_coverage,
        "total_modified_lines": total_modified_lines,
        "covered_modified_lines": covered_modified_lines,
        "pr_coverage": pr_coverage,
        "minimal_coverage": minimal_coverage,
        "has_go_changes": has_go_changes,
        "has_pr_coverage": total_modified_lines > 0,
        "approved": pr_coverage > minimal_coverage,
    }
    with open(output_path, "w") as summary_file:
        json.dump(summary, summary_file, indent=2, sort_keys=True)
        summary_file.write("\n")
    return summary


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Merge coverage files and calculate coverage based on diff.")

    parser.add_argument(
        '-coverage_files',
        nargs='+',
        required=True,
        help='List of coverage.out files to merge.'
    )

    parser.add_argument(
        '-diff_path',
        type=str,
        default='diff.patch',
        help='Path to the diff file. Default is "diff.patch".'
    )

    parser.add_argument(
        '-minimal_coverage',
        type=float,
        default=0.75,
        help='Minimal coverage percentage required. Default to 0.75.'
    )

    parser.add_argument(
        '-count_by_line',
        action='store_true',
        default=False,
        help='Count coverage by line instead of block. Default is False (count by block).'
    )

    parser.add_argument(
        '-summary_path',
        type=str,
        default='coverage_summary.json',
        help='Path for the machine-readable coverage summary.'
    )

    args = parser.parse_args()

    total_blocks, covered_blocks, overall_coverage = merge_coverage_files('merged_coverage.out', *args.coverage_files)
    logging.info(f"Total code blocks: {total_blocks}, Covered blocks: {covered_blocks}, Coverage: {overall_coverage:.2%}")

    # 调用主函数
    diff_path = args.diff_path  # 可以根据实际情况修改路径
    coverage_path = 'merged_coverage.out'  # 可以根据实际情况修改路径
    total_modified_lines, covered_modified_lines, pr_coverage = diff_coverage(diff_path, coverage_path, count_by_line=args.count_by_line)
    logging.info(f"total_modified_lines: {total_modified_lines}, covered_modified_lines: {covered_modified_lines}, coverage_percentage:{pr_coverage:.2%}")

    summary = write_coverage_summary(
        args.summary_path,
        total_blocks,
        covered_blocks,
        overall_coverage,
        total_modified_lines,
        covered_modified_lines,
        pr_coverage,
        args.minimal_coverage,
        has_go_changes=os.path.exists("pr_coverage.out"),
    )

    if not summary["approved"]:
        parse_file_coverage(args.minimal_coverage)
        logging.warning(f"The code coverage:{pr_coverage:.2%} is below or equal {args.minimal_coverage:.2%}, not approved.")
        sys.exit(1)

    logging.info(f"The code coverage:{pr_coverage:.2%} is above {args.minimal_coverage:.2%}, pass.")
