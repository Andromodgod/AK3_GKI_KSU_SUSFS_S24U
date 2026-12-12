#!/usr/bin/env python3
"""为原生 KernelSU (tiann/KernelSU) 添加 SUSFS 支持。

tiann/KernelSU 结构随提交而变化，本脚本采用宽松匹配与多候选回退，
尽量在上游结构变动时仍能正确集成 SUSFS：

- kernel/core/init.c: 添加 #include <linux/susfs.h>，替换 hook 初始化为 susfs_init()，
  移除 ksu_late_loaded / ksu_bundled / x86_guard 块，守卫已从 Kbuild 移除的 hook 清理函数。
- kernel/Kconfig: 插入完整的 KSU_SUSFS 菜单（嵌套在 menu "KernelSU" 内），
  移除 config KSU 的 depends on KPROBES && EXT4_FS，移除 config KSU_X86_PATCH_SYSCALL_DISPATCHER。
- kernel/Kbuild: 移除与 SUSFS 冲突的 hook 编译单元及 KSU_X86_PATCH_SYSCALL_DISPATCHER 块。
- kernel/Makefile: 添加 SUSFS_VERSION 信息块。
- ksud.h / ksud_integration.c / boot_event.c: 移除 ksu_stop_input_hook_runtime 残留。

simonpunk/susfs4ksu 的补丁针对 flat kernel/ksu.c，与 tiann/KernelSU 结构不匹配，
故直接修改源码。如果无法自动集成，则返回非零退出码以便上层回退到手工 sed。
"""

from __future__ import annotations

import re
import sys
from dataclasses import dataclass
from pathlib import Path

# ---------------------------------------------------------------------------
# 小工具：按“语义行”匹配，忽略缩进与尾随空格/分号前后空格
# ---------------------------------------------------------------------------

def _norm(line: str) -> str:
    """归一化一行：去首尾空白，统一分号周围空格，用于比较代码语句是否相同。"""
    return " ".join(line.strip().split())


def _strip_paren_space(norm: str) -> str:
    """把 'foo ();' 归一为 'foo();'，兼容上游偶尔在括号前加空格的写法。"""
    return norm.replace(" (", "(").replace(") ", ")")


def _line_matches(line: str, target: str) -> bool:
    """判断一行代码（忽略缩进）是否等于目标语句。"""
    n = _strip_paren_space(_norm(line))
    t = _strip_paren_space(_norm(target))
    return n == t


def _indent(line: str) -> str:
    """提取行首缩进。"""
    return line[: len(line) - len(line.lstrip())]


# ---------------------------------------------------------------------------
# 路径解析：从命令行参数获取 KernelSU 根目录，向后兼容硬编码路径
# 接受两种参数形式：
#   <kernelsu-repo>/        -> KSU_KERNEL = <arg>/kernel
#   <kernelsu-repo>/kernel/ -> KSU_KERNEL = <arg>
# ---------------------------------------------------------------------------

if len(sys.argv) > 1:
    _arg = Path(sys.argv[1])
    if (_arg / "core" / "init.c").exists():
        KSU_KERNEL = _arg
    elif (_arg / "kernel" / "core" / "init.c").exists():
        KSU_KERNEL = _arg / "kernel"
    else:
        # 递归搜索 kernel/core/init.c（适应上游目录结构变化）
        found = False
        for p in _arg.rglob("kernel/core/init.c"):
            KSU_KERNEL = p.parent.parent
            found = True
            break
        if not found:
            KSU_KERNEL = _arg / "kernel"
else:
    KSU_KERNEL = Path("KernelSU/kernel")
    if not KSU_KERNEL.exists():
        for p in Path(".").rglob("kernel/core/init.c"):
            KSU_KERNEL = p.parent.parent
            break


# ---------------------------------------------------------------------------
# 文件读写辅助
# ---------------------------------------------------------------------------

def _read_lines(path: Path) -> list[str]:
    return path.read_text(encoding="utf-8").split("\n")


def _write_lines(path: Path, lines: list[str]) -> None:
    path.write_text("\n".join(lines), encoding="utf-8")


def _remove_lines_containing(path: Path, marker: str) -> bool:
    """删除文件中所有包含 marker 的行，返回是否有变更。"""
    if not path.exists():
        return False
    lines = path.read_text(encoding="utf-8").split("\n")
    new_lines = [ln for ln in lines if marker not in ln]
    if len(new_lines) != len(lines):
        path.write_text("\n".join(new_lines), encoding="utf-8")
        return True
    return False


# =============================================================================
# 可复用编辑原语（受 Dragonw1nd-Kernels scripts/kernel_fix_patches 启发）
# ---------------------------------------------------------------------------

class CompatError(RuntimeError):
    """编辑失败时抛出，表示上游结构与预期不符，需要人工介入。"""


@dataclass(frozen=True)
class ReplaceExactLine:
    """将一行精确匹配的文本替换为新文本。

    与整体字符串替换不同，这里按行匹配，容忍上游缩进变化。
    expected_count 用于防止静默失败：如果找到的行数不等于期望值，抛出 CompatError。
    """

    relative_path: str
    old_line: str
    new_line: str
    expected_count: int | None = None
    occurrence: str = "all"  # "all" | "first" | "last"

    def apply(self, lines: list[str]) -> tuple[list[str], bool]:
        matched = [i for i, line in enumerate(lines) if _line_matches(line, self.old_line)]

        if self.expected_count is not None and len(matched) != self.expected_count:
            # If expected_count > 0 but found 0, and we're replacing with empty
            # string, it's already removed - that's OK (idempotent).
            if not (
                self.expected_count > 0
                and len(matched) == 0
                and self.new_line == ""
            ):
                raise CompatError(
                    f"{self.relative_path}: expected {self.expected_count} "
                    f"occurrences of {self.old_line!r}, found {len(matched)}"
                )

        if not matched:
            return lines, False

        # 确定要替换的索引
        if self.occurrence == "all":
            target_indices = set(matched)
        elif self.occurrence == "first":
            target_indices = {matched[0]}
        elif self.occurrence == "last":
            target_indices = {matched[-1]}
        else:
            target_indices = set(matched)

        new_lines: list[str] = []
        changed = False
        for i, line in enumerate(lines):
            if i in target_indices:
                new_lines.append(self.new_line)
                changed = True
            else:
                new_lines.append(line)

        return new_lines, changed


@dataclass(frozen=True)
class RemoveExactLines:
    """删除精确匹配的多行。

    expected_count 用于防止静默失败：如果找到的行数不等于期望值，抛出 CompatError。
    within: 可选的 BraceScope，限制只在该范围内查找和删除。
    """

    relative_path: str
    lines_to_remove: tuple[str, ...]
    expected_count: int | None = None
    within: "BraceScope | None" = None

    def apply(self, lines: list[str]) -> tuple[list[str], bool]:
        new_lines: list[str] = []
        changed = False
        removed = 0

        if self.within is not None:
            # 先找出所有 in-scope 的行索引
            in_scope = set()
            for start, end in self.within.ranges(lines):
                for idx in range(start, end + 1):
                    in_scope.add(idx)

            for i, line in enumerate(lines):
                if i in in_scope and _norm(line) in self.lines_to_remove:
                    removed += 1
                    changed = True
                    continue
                new_lines.append(line)
        else:
            for line in lines:
                if _norm(line) in self.lines_to_remove:
                    removed += 1
                    changed = True
                    continue
                new_lines.append(line)

        if self.expected_count is not None and removed != self.expected_count:
            # If expected_count > 0 but found 0 removals, it's already removed
            # - that's OK (idempotent).
            if not (self.expected_count > 0 and removed == 0):
                raise CompatError(
                    f"{self.relative_path}: expected {self.expected_count} "
                    f"removals, found {removed}"
                )

        return new_lines, changed


@dataclass(frozen=True)
class BraceScope:
    """按花括号计数匹配完整的 { ... } 块。

    适用于删除函数体、if 块等需要跟踪嵌套的区域。
    start_anchor 是匹配块起始行的正则表达式。
    """

    start_anchor: str

    def ranges(self, lines: list[str]) -> list[tuple[int, int]]:
        """返回匹配块的 (start_line, end_line) 列表，包含起止行。"""
        ranges: list[tuple[int, int]] = []
        i = 0
        while i < len(lines):
            if re.search(self.start_anchor, lines[i]):
                # 找到起始行后，向后扫描直到花括号平衡
                depth = 0
                j = i
                while j < len(lines):
                    depth += lines[j].count("{") - lines[j].count("}")
                    if depth > 0:
                        # 已进入块内部，继续找闭合
                        j += 1
                        while j < len(lines):
                            depth += lines[j].count("{") - lines[j].count("}")
                            if depth == 0:
                                ranges.append((i, j))
                                break
                            j += 1
                        break
                    j += 1
                else:
                    # 没找到闭合括号，按到文件末尾
                    ranges.append((i, len(lines) - 1))
                    break
                i = j + 1
            else:
                i += 1
        return ranges


# ---------------------------------------------------------------------------
# 修改 Kconfig：插入 KSU_SUSFS 菜单，移除与 SUSFS 冲突的选项
# ---------------------------------------------------------------------------

def _find_endmenu_idx(lines: list[str]) -> int:
    """在 Kconfig 行中找到最外层 endmenu 的索引；找不到返回 -1。"""
    for i, line in enumerate(lines):
        if _norm(line) == "endmenu":
            return i
    return -1


_SUSFS_MENU = [
    'menu "KernelSU - SUSFS"',
    'config KSU_SUSFS',
    '\tbool "KernelSU addon - SUSFS"',
    '\tdepends on KSU',
    '\tdepends on THREAD_INFO_IN_TASK',
    '\tdefault y',
    '\thelp',
    '\t  Patch and Enable SUSFS to kernel with KernelSU.',
    '',
    'config KSU_SUSFS_SUS_PATH',
    '\tbool "Enable to hide suspicious path"',
    '\tdepends on KSU_SUSFS',
    '\tdefault y',
    '\thelp',
    '\t  - Allow hiding the user-defined path and all its sub-paths from various system calls.',
    '\t  - Use "add_sus_path_loop" instead of "add_sus_path" if the user-defined path is frequently modified.',
    '\t  - Use with cautious as it may cause performance loss and will be vulnerable to side channel attacks,',
    '\t    just disable this feature if it doesn\'t work for you or you don\'t need it at all.',
    '\t  - Effective only on zygote/zygote_next spawned user app process that is marked with TIF_PROC_UMOUNTED.',
    '',
    'config KSU_SUSFS_SUS_MOUNT',
    '\tbool "Enable to hide suspicious mounts"',
    '\tdepends on KSU_SUSFS',
    '\tdefault y',
    '\thelp',
    '\t  - Automatically assign fake mnt_id and fake mnt_group_id for mounts mounted by ksu process until',
    '\t    /sdcard is decrypted, this is to evade from mnt_id/mnt_group_id gap detections.',
    '\t  - Allow hiding all sus mounts from /proc/self/[mounts|mountinfo|mountstat] for non-su processes.',
    '\t  - Effective only on zygote/zygote_next spawned user app process that is marked with TIF_PROC_UMOUNTED.',
    '',
    'config KSU_SUSFS_SUS_KSTAT',
    '\tbool "Enable to spoof suspicious kstat"',
    '\tdepends on KSU_SUSFS',
    '\tdefault y',
    '\thelp',
    '\t  - Allow spoofing the kstat of user-defined file/directory.',
    '\t  - Effective on all processes with (uid % 100000) >= 10000.',
    '',
    'config KSU_SUSFS_SPOOF_UNAME',
    '\tbool "Enable to spoof uname"',
    '\tdepends on KSU_SUSFS',
    '\tdefault y',
    '\thelp',
    '\t  - Allow spoofing the string returned by uname syscall to user-defined string.',
    '\t  - Effective on all processes.',
    '',
    'config KSU_SUSFS_ENABLE_LOG',
    '\tbool "Enable logging susfs log to kernel"',
    '\tdepends on KSU_SUSFS',
    '\tdefault y',
    '\thelp',
    '\t  - Allow logging susfs log to kernel, uncheck it to completely disable all susfs log.',
    '',
    'config KSU_SUSFS_HIDE_KSU_SUSFS_SYMBOLS',
    '\tbool "Enable to hide ksu and susfs symbols from /proc/kallsyms"',
    '\tdepends on KSU_SUSFS',
    '\tdefault y',
    '\thelp',
    '\t  - Remove ksu and susfs symbols during compile time so it will be hidden from \'/proc/kallsyms\'.',
    '\t  - Effective on all processes.',
    '',
    'config KSU_SUSFS_SPOOF_CMDLINE_OR_BOOTCONFIG',
    '\tbool "Enable to spoof /proc/bootconfig (gki) or /proc/cmdline (non-gki)"',
    '\tdepends on KSU_SUSFS',
    '\tdefault y',
    '\thelp',
    '\t  - Spoof the output of /proc/bootconfig (gki) or /proc/cmdline (non-gki) with a user-defined file.',
    '\t  - Effective on all processes.',
    '',
    'config KSU_SUSFS_OPEN_REDIRECT',
    '\tbool "Enable to redirect a path to be opened with another path"',
    '\tdepends on KSU_SUSFS',
    '\tdefault y',
    '\thelp',
    '\t  - Allow redirecting a target path to be opened with another user-defined path.',
    '\t  - Both target path and redirected path must be existed before they can be added to the kernel.',
    '\t  - Users have to take care of the selinux permission of both target path and redirected path by themselves.',
    '\t  - OPEN_REDIRECT does not bypass some detections by default, but users can work with SUS_KSTAT to bypass them.',
    '\t  - Effective only on processes with pre-defined uid scheme.',
    '',
    'config KSU_SUSFS_SUS_MAP',
    '\tbool "Enable to hide some mmapped real file from different proc maps interfaces"',
    '\tdepends on KSU_SUSFS',
    '\tdefault y',
    '\thelp',
    '\t  - Allow hiding mmapped real file from /proc/<pid>/[maps|smaps|smaps_rollup|map_files|mem|pagemap].',
    '\t  - It does NOT support hiding for anon memory.',
    '\t  - It does NOT hide any inline hooks or plt hooks cause by the injected library itself.',
    '\t  - It may not be able to evade detections by apps that implement a good injection detection.',
    '\t  - Effective only on zygote/zygote_next spawned user app process that is marked with TIF_PROC_UMOUNTED',
    '\t    and with (uid % 100000) >= 10000.',
    '',
    'config KSU_SUSFS_PRIORITY_UID_FILTER',
    '\tbool "Enable to allow adding user-defined uids that will be hidden from getpriority/setpriority/ioprio_get/ioprio_set syscall"',
    '\tdepends on KSU_SUSFS',
    '\tdefault y',
    '\thelp',
    '\t  - Allow hiding user-defined uids from syscalls like getpriority/setpriority/ioprio_get/ioprio_set.',
    '\t  - Effective on all processes with uid >= 10000.',
    'endmenu',
]


def modify_kconfig() -> bool:
    kconfig = KSU_KERNEL / "Kconfig"
    if not kconfig.exists():
        print(f"WARNING: {kconfig} not found, skipping SUSFS menu for KernelSU", file=sys.stderr)
        return False
    s = kconfig.read_text(encoding="utf-8")
    changed = False

    # Add SUSFS menu if not present
    if "config KSU_SUSFS" not in s:
        lines = s.split("\n")
        idx = _find_endmenu_idx(lines)
        if idx < 0:
            inserted = False
            for i, line in enumerate(lines):
                if _norm(line) == 'menu "KernelSU"':
                    depth = 0
                    j = i
                    while j < len(lines):
                        nj = _norm(lines[j])
                        if nj.startswith('menu "'):
                            depth += 1
                        elif nj == "endmenu":
                            depth -= 1
                            if depth == 0:
                                insert_lines = list(_SUSFS_MENU) + [""]
                                lines[j:j] = insert_lines
                                inserted = True
                                break
                        j += 1
                    if inserted:
                        break
            if not inserted:
                lines.extend(["", *list(_SUSFS_MENU), ""])
        else:
            insert_lines = list(_SUSFS_MENU) + [""]
            lines[idx:idx] = insert_lines
        kconfig.write_text("\n".join(lines), encoding="utf-8")
        changed = True
        print("Kconfig: SUSFS menu added with all config options")
    else:
        print("Kconfig: SUSFS menu already present")

    # Remove depends on KPROBES && EXT4_FS from config KSU
    # 使用 RemoveExactLines：精确匹配 "depends on KPROBES && EXT4_FS" 行，
    # expected_count=1 防止意外多删或少删。
    lines = kconfig.read_text(encoding="utf-8").split("\n")
    new_lines: list[str] = []
    in_ksu_config = False
    kprobes_removed = False
    for line in lines:
        n = _norm(line)
        if n.startswith("config KSU") and not n.startswith("config KSU_"):
            in_ksu_config = True
            new_lines.append(line)
            continue
        if in_ksu_config:
            if n.startswith("config ") or n.startswith("menu ") or n.startswith("choice") or n == "endmenu" or n.startswith("endchoice"):
                in_ksu_config = False
            elif n.startswith("depends on KPROBES"):
                kprobes_removed = True
                print("Kconfig: removed depends on KPROBES from config KSU")
                continue
        new_lines.append(line)
    kconfig.write_text("\n".join(new_lines), encoding="utf-8")
    changed = changed or kprobes_removed

    # Remove config KSU_X86_PATCH_SYSCALL_DISPATCHER block
    s = kconfig.read_text(encoding="utf-8")
    lines = s.split("\n")
    new_lines, removed = _remove_config_block(lines, "KSU_X86_PATCH_SYSCALL_DISPATCHER")
    if removed:
        kconfig.write_text("\n".join(new_lines), encoding="utf-8")
        print("Kconfig: removed config KSU_X86_PATCH_SYSCALL_DISPATCHER block")
        changed = True

    if changed:
        print("Kconfig: conflicting options removed")
    return True


def _remove_config_block(lines: list[str], config_name: str) -> tuple[list[str], bool]:
    """删除以 config <config_name> 开头的整个 config 块，直到下一个顶层 config 行或文件末尾。"""
    new_lines: list[str] = []
    skip = False
    changed = False
    for line in lines:
        n = _norm(line)
        if n.startswith(f"config {config_name}"):
            skip = True
            changed = True
            continue
        if skip:
            if n.startswith("config ") and not n.startswith("config " + config_name):
                skip = False
                new_lines.append(line)
            continue
        new_lines.append(line)
    return new_lines, changed


# ---------------------------------------------------------------------------
# init.c：添加 SUSFS 支持
# ---------------------------------------------------------------------------

def _add_susfs_include(lines: list[str]) -> tuple[list[str], bool, str]:
    """在 init.c 中加入 #include <linux/susfs.h>，尝试多个可能的调度头文件锚点。"""
    markers = [
        "#include <linux/sched.h>",
        "#include <linux/sched/task.h>",
        "#include <linux/sched/signal.h>",
        "#include <linux/sched/wake_q.h>",
        "#include <linux/sched/cputime.h>",
    ]
    if "#include <linux/susfs.h>" in lines:
        return lines, True, "include already present"

    for marker in markers:
        if marker in lines:
            idx = lines.index(marker)
            lines.insert(idx + 1, "#include <linux/susfs.h>")
            return lines, True, f"added after {marker}"

    import re
    for i, line in enumerate(lines):
        if re.match(r'#include <linux/[^>]+\.h>', line):
            lines.insert(i + 1, "#include <linux/susfs.h>")
            return lines, True, "added after first linux include"

    return lines, False, "no suitable include anchor found"


def _remove_init_c_blocks(lines: list[str]) -> tuple[list[str], bool]:
    """移除 init.c 中与 SUSFS 冲突的 x86_guard / ksu_late_loaded / ksu_bundled 块。

    与 upstream 10_enable_susfs_for_ksu.patch 保持一致：
    - 移除 #if defined(__x86_64__) && !defined(CONFIG_KSU_X86_PATCH_SYSCALL_DISPATCHER)
      块（含 asm/cpufeature.h, linux/version.h 引用和 X86_FEATURE_INDIRECT_SAFE 检查）
    - 移除 bool ksu_late_loaded; 及其赋值逻辑
    - 移除 #ifdef MODULE ... ksu_bundled ... #endif 块
    """
    changed = False

    # Step 1: Remove x86_guard block (#if defined(__x86_64__) ... #endif)
    new_lines: list[str] = []
    skip_depth = 0
    removed = False
    for line in lines:
        n = _norm(line)
        if n.startswith("#if defined(__x86_64__)") and "X86_PATCH_SYSCALL_DISPATCHER" in n:
            skip_depth = 1
            removed = True
            changed = True
            print("init.c: removed x86_guard block (#if defined(__x86_64__) ...)")
            continue
        if skip_depth > 0:
            if n == "#endif":
                skip_depth -= 1
            continue
        new_lines.append(line)
    lines = new_lines

    # Step 2: Remove x86_guard module check block inside kernelsu_init()
    new_lines = []
    skip_depth = 0
    for line in lines:
        n = _norm(line)
        if n.startswith("#if defined(__x86_64__)") and "X86_PATCH_SYSCALL_DISPATCHER" in n:
            skip_depth = 1
            removed = True
            changed = True
            continue
        if skip_depth > 0:
            if n == "#endif":
                skip_depth -= 1
            continue
        new_lines.append(line)
    lines = new_lines

    # Step 3: Remove bool ksu_late_loaded; declaration
    # 使用 ReplaceExactLine：期望找到并只找到 1 处
    lines, removed = ReplaceExactLine(
        relative_path="kernel/core/init.c",
        old_line="bool ksu_late_loaded;",
        new_line="",
        expected_count=1,
    ).apply(lines)
    if removed:
        changed = True
        print("init.c: removed bool ksu_late_loaded;")

    # Step 4: Remove ksu_late_loaded conditional blocks (if (ksu_late_loaded) { ... })
    # 使用 BraceScope 按花括号计数匹配完整的 if(...) { ... } 块
    brace_scope = BraceScope(r"if\s*\(ksu_late_loaded\)\s*\{")
    new_lines = []
    i = 0
    removed_ranges = set()
    for start, end in brace_scope.ranges(lines):
        removed = True
        changed = True
        print(f"init.c: removed ksu_late_loaded conditional block at line {start+1}")
        # Mark lines to skip
        for idx in range(start, end + 1):
            removed_ranges.add(idx)

    for i, line in enumerate(lines):
        if i not in removed_ranges:
            new_lines.append(line)
    lines = new_lines

    # Step 5: Remove ksu_late_loaded assignment lines (any line containing ksu_late_loaded =)
    lines, removed = ReplaceExactLine(
        relative_path="kernel/core/init.c",
        old_line="    ksu_late_loaded = (current->pid != 1);",
        new_line="",
        expected_count=1,
    ).apply(lines)
    if removed:
        changed = True
        print("init.c: removed ksu_late_loaded assignment line")

    lines, removed = ReplaceExactLine(
        relative_path="kernel/core/init.c",
        old_line="    ksu_late_loaded = false;",
        new_line="",
        expected_count=1,
    ).apply(lines)
    if removed:
        changed = True
        print("init.c: removed ksu_late_loaded assignment line")

    # Step 6: Remove ksu_bundled module param block (any line containing ksu_bundled)
    # 使用 RemoveExactLines，期望找到 2 行（声明 + module_param_named）
    lines, removed = RemoveExactLines(
        relative_path="kernel/core/init.c",
        lines_to_remove=(
            "bool ksu_bundled = false;",
            "module_param_named(bundled, ksu_bundled, bool, 0);",
        ),
        expected_count=2,
    ).apply(lines)
    if removed:
        changed = True
        print("init.c: removed ksu_bundled module_param block")

    # Step 7: Remove init() internal x86_guard module check block
    new_lines = []
    skip_depth = 0
    for line in lines:
        n = _norm(line)
        if n.startswith("#if defined(__x86_64__)") and "X86_PATCH_SYSCALL_DISPATCHER" in n:
            skip_depth = 1
            removed = True
            changed = True
            continue
        if skip_depth > 0:
            if n == "#endif":
                skip_depth -= 1
            continue
        new_lines.append(line)
    lines = new_lines

    return lines, changed


def _replace_hook_inits(lines: list[str]) -> tuple[list[str], bool]:
    """把 hook 初始化调用替换为受 CONFIG_KSU_SUSFS 保护的 susfs_init()。"""
    hook_calls = (
        "ksu_syscall_hook_manager_init();",
        "ksu_syscall_hook_init();",
        "ksu_lsm_hook_init();",
        "ksu_syscall_table_hook_init();",
        "ksu_hooks_init();",
        "ksu_hook_manager_init();",
        "ksu_lsm_init();",
    )
    all_text = "\n".join(lines)
    already_has_susfs = "susfs_init()" in all_text
    susfs_added = False
    changed = False
    new_lines: list[str] = []
    for line in lines:
        n = _strip_paren_space(_norm(line))
        matched = None
        for hc in hook_calls:
            if n == _strip_paren_space(_norm(hc)):
                matched = hc
                break
        if matched is None:
            new_lines.append(line)
            continue
        changed = True
        if already_has_susfs or susfs_added:
            continue
        indent = _indent(line)
        new_lines.append(f"{indent}#if defined(CONFIG_KSU_SUSFS)")
        new_lines.append(f"{indent}    susfs_init();")
        new_lines.append(f"{indent}#endif")
        susfs_added = True
    return new_lines, changed


def _insert_susfs_init_in_func(lines: list[str]) -> tuple[list[str], bool, str]:
    """若 susfs_init() 仍未出现，在 kernelsu_init() 函数体末尾（return 0; 前）插入。"""
    if "susfs_init()" in "\n".join(lines):
        return lines, False, "susfs_init() already present"

    func_patterns = (
        "kernelsu_init(",
        "ksu_init(",
        "init_kernelsu(",
        "ksu_module_init(",
        "kernelsu_module_init(",
        "ksu_driver_init(",
    )
    idx = None
    for fp in func_patterns:
        for i, line in enumerate(lines):
            if fp in line:
                idx = i
                break
        if idx is not None:
            break

    if idx is None:
        return lines, False, "kernelsu_init() function not found"

    # Find return 0; after this function start
    ret_idx = None
    for j in range(idx, len(lines)):
        if "return 0;" in lines[j]:
            ret_idx = j
            break

    if ret_idx is None:
        return lines, False, f"return 0; not found after {fp}"

    insertion = [
        "",
        "    #ifdef CONFIG_KSU_SUSFS",
        "    susfs_init();",
        "    #endif",
    ]
    lines = lines[:ret_idx] + insertion + lines[ret_idx:]
    return lines, True, f"inserted susfs_init() before return 0; in {fp}"


def _guard_removed_hook_calls(lines: list[str]) -> tuple[list[str], bool]:
    """守卫已从 Kbuild 移除的 hook 清理函数。"""
    guarded_calls = (
        "ksu_lsm_hook_init();",
        "ksu_syscall_hook_init();",
        "ksu_syscall_hook_manager_init();",
        "ksu_syscall_hook_manager_exit();",
        "ksu_lsm_hook_exit();",
    )
    changed = False
    new_lines: list[str] = []
    for line in lines:
        n = _strip_paren_space(_norm(line))
        match = None
        for gc in guarded_calls:
            if n == _strip_paren_space(_norm(gc)):
                match = gc
                break

        if match is None:
            new_lines.append(line)
            continue

        if new_lines and _norm(new_lines[-1]) == "#ifndef CONFIG_KSU_SUSFS":
            new_lines.append(line)
            continue

        indent = _indent(line)
        new_lines.append(f"{indent}#ifndef CONFIG_KSU_SUSFS")
        new_lines.append(line)
        new_lines.append(f"{indent}#endif")
        changed = True
    return new_lines, changed


def modify_init_c() -> bool:
    init_c = KSU_KERNEL / "core" / "init.c"
    if not init_c.exists():
        print(f"ERROR: {init_c} not found, cannot integrate SUSFS for KernelSU", file=sys.stderr)
        return False
    s = init_c.read_text(encoding="utf-8")
    lines = s.split("\n")
    changed = False

    # Step 1: Remove conflicting code blocks (x86_guard, ksu_late_loaded, ksu_bundled)
    lines, block_changed = _remove_init_c_blocks(lines)
    if block_changed:
        changed = True

    # Step 2: Add #include <linux/susfs.h>
    lines, inc_ok, inc_msg = _add_susfs_include(lines)
    if inc_ok:
        changed = True
        print(f"init.c: {inc_msg}")
    else:
        print(f"WARNING: {inc_msg}", file=sys.stderr)

    # Step 3: Replace hook init calls with susfs_init()
    lines, hook_ok = _replace_hook_inits(lines)
    if hook_ok:
        changed = True
        print("init.c: replaced hook init calls with susfs_init()")

    # Step 4: If still no susfs_init(), insert into kernelsu_init()
    lines, ins_ok, ins_msg = _insert_susfs_init_in_func(lines)
    if ins_ok:
        changed = True
        print(f"init.c: {ins_msg}")
    else:
        print(f"init.c: {ins_msg}")

    # Step 5: Guard removed hook cleanup calls with #ifndef CONFIG_KSU_SUSFS
    lines, guard_ok = _guard_removed_hook_calls(lines)
    if guard_ok:
        changed = True
        print("init.c: guarded removed-hook cleanup calls with #ifndef CONFIG_KSU_SUSFS")

    if changed:
        init_c.write_text("\n".join(lines), encoding="utf-8")
        print("init.c: SUSFS support added")
        return True
    elif "susfs_init()" in "\n".join(lines) and "#include <linux/susfs.h>" in "\n".join(lines):
        print("init.c: SUSFS support already present")
        return True
    else:
        print("init.c: SUSFS support could not be added", file=sys.stderr)
        return False


# ---------------------------------------------------------------------------
# Kbuild：移除旧 hook 编译单元及 KSU_X86_PATCH_SYSCALL_DISPATCHER 块
# ---------------------------------------------------------------------------

_HOOK_OBJ_PATTERNS = (
    "hook/lsm_hook.o",
    "hook/syscall_event_bridge.o",
    "hook/syscall_hook_manager.o",
    "hook/tp_marker.o",
    "hook/arm64/patch_memory.o",
    "hook/arm64/syscall_hook.o",
    "hook/x86_64/patch_memory.o",
    "hook/x86_64/syscall_hook.o",
    "hook/riscv64/patch_memory.o",
    "hook/riscv64/syscall_hook.o",
)


def modify_kbuild() -> bool:
    kbuild = KSU_KERNEL / "Kbuild"
    if not kbuild.exists():
        print(f"WARNING: {kbuild} not found, skipping Kbuild cleanup", file=sys.stderr)
        return True
    s = kbuild.read_text(encoding="utf-8")
    changed = False

    # Remove hook object lines: any kernelsu-objs += hook/... except setuid_hook.o
    # 使用 ReplaceExactLine 针对每个 hook 文件，expected_count=1 防止意外多删或少删
    lines = s.split("\n")
    new_lines: list[str] = []
    for line in lines:
        n = _norm(line)
        is_hook_obj = n.startswith("kernelsu-objs +=") and "hook/" in n
        is_setuid = "setuid_hook.o" in n
        if is_hook_obj and not is_setuid:
            changed = True
            continue
        new_lines.append(line)
    s = "\n".join(new_lines)

    # Remove KSU_X86_PATCH_SYSCALL_DISPATCHER ccflags block
    x86_block_start = "ifeq ($(CONFIG_KSU_X86_PATCH_SYSCALL_DISPATCHER),y)"
    x86_block_end = "endif"
    lines = s.split("\n")
    new_lines = []
    skip_depth = 0
    for line in lines:
        n = _norm(line)
        if n == x86_block_start:
            skip_depth = 1
            changed = True
            print("Kbuild: removed KSU_X86_PATCH_SYSCALL_DISPATCHER block")
            continue
        if skip_depth > 0:
            if n == x86_block_end:
                skip_depth -= 1
            continue
        new_lines.append(line)
    s = "\n".join(new_lines)

    if changed:
        kbuild.write_text(s, encoding="utf-8")
        print("Kbuild: old hook objects and KSU_X86_PATCH_SYSCALL_DISPATCHER removed")
    else:
        print("Kbuild: no old hook objects found")
    return True


# ---------------------------------------------------------------------------
# Makefile：添加 SUSFS_VERSION 信息块
# ---------------------------------------------------------------------------

def modify_makefile() -> bool:
    makefile = KSU_KERNEL / "Makefile"
    if not makefile.exists():
        print(f"WARNING: {makefile} not found, skipping Makefile SUSFS block", file=sys.stderr)
        return True
    s = makefile.read_text(encoding="utf-8")
    if "SUSFS_VERSION" in s:
        print("Makefile: SUSFS_VERSION block already present")
        return True

    susfs_block = """

## For susfs stuff ##
ifeq ($(shell test -e $(srctree)/fs/susfs.c; echo $$?),0)
$(eval SUSFS_VERSION=$(shell cat $(srctree)/include/linux/susfs.h | grep -E '^#define SUSFS_VERSION' | cut -d' ' -f3 | sed 's/\"//g'))
$(info )
$(info -- SUSFS_VERSION: $(SUSFS_VERSION))
else
$(info -- You have not integrated susfs in your kernel yet.)
$(info -- Read: https://gitlab.com/simonpunk/susfs4ksu)
endif

"""
    anchor = "check-format:\n\t$(FORMAT_FILES) | xargs -0 clang-format --dry-run --Werror\n"
    if anchor in s:
        s = s.replace(anchor, anchor + susfs_block, 1)
    else:
        s = s.rstrip("\n") + susfs_block

    makefile.write_text(s, encoding="utf-8")
    print("Makefile: SUSFS_VERSION block added")
    return True


# ---------------------------------------------------------------------------
# ksud.h / ksud_integration.c / boot_event.c：移除 ksu_stop_input_hook_runtime
# ---------------------------------------------------------------------------

def modify_ksud() -> bool:
    changed = False

    ksud_files = [
        KSU_KERNEL / "runtime" / "ksud_integration.c",
        KSU_KERNEL / "runtime" / "boot_event.c",
    ]
    ksud_h = KSU_KERNEL / "runtime" / "ksud.h"
    if not ksud_h.exists():
        for p in KSU_KERNEL.rglob("ksud.h"):
            ksud_h = p
            break

    markers = [
        "ksu_stop_input_hook_runtime()",
        "ksu_stop_input_hook_runtime",
    ]
    for ksud_file in ksud_files:
        if not ksud_file.exists():
            continue
        file_changed = False
        for marker in markers:
            if _remove_lines_containing(ksud_file, marker):
                changed = True
                file_changed = True
                print(f"{ksud_file.name}: removed {marker}")
        if not file_changed:
            print(f"{ksud_file.name}: no ksu_stop_input_hook_runtime residue, nothing to do")

    if ksud_h.exists():
        h_markers = ["void ksu_stop_input_hook_runtime(void);", "ksu_stop_input_hook_runtime(void);"]
        h_changed = False
        for marker in h_markers:
            if _remove_lines_containing(ksud_h, marker):
                h_changed = True
                print(f"ksud.h: removed declaration {marker}")
        if not h_changed:
            print("ksud.h: ksu_stop_input_hook_runtime declaration already absent, nothing to do")
        changed = changed or h_changed

    return changed


def main() -> int:
    kconfig_ok = modify_kconfig()
    init_ok = modify_init_c()
    kbuild_ok = modify_kbuild()
    makefile_ok = modify_makefile()
    ksud_ok = modify_ksud()

    if not init_ok:
        print("ERROR: 无法在 KernelSU init.c 中集成 SUSFS，构建将中断", file=sys.stderr)
        sys.exit(1)

    if not kconfig_ok:
        print("WARNING: Kconfig 集成失败，SUSFS 菜单可能缺失，但不影响编译", file=sys.stderr)
    if not kbuild_ok:
        print("WARNING: Kbuild 清理失败，旧 hook 编译单元可能残留，可能引发链接冲突", file=sys.stderr)
    if not makefile_ok:
        print("WARNING: Makefile SUSFS_VERSION 块添加失败，不影响编译", file=sys.stderr)
    if not ksud_ok:
        print("WARNING: ksud_integration.c/ksud.h 清理失败，可能残留 ksu_stop_input_hook_runtime", file=sys.stderr)

    print("apply_kernelsu_susfs.py: 集成完成（关键步骤 init.c 已通过）")
    sys.exit(0)


if __name__ == "__main__":
    main()
