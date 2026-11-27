import regex as re
import os
import zlib
# pandas 已移除：DataFrame+iterrows 替换为 range+list 索引（优化1）
import logging
from datetime import datetime
from functools import lru_cache
import pickle

from .preprocessing import preprocess
from .postprocessing import correct_single_template
from .utils import _is_pure_wildcard, _literal_parts, _template_pattern
from src.common.global_config import GlobalConfig

logger = logging.getLogger(__name__)

# shallow_tree 路由常量词过滤规则；只影响路由键，不修改日志 Token。
route_stopwords = set("""
    a an the
    and or but if because as while until so than not
    to of on for with at by from in into about against between through during
    it its no
    this that these those which what
    is are was were be been being
    do does did doing have has had having
    will should could would
    here there then when where how
""".split())

route_token_edge_punctuation = ".,;:!?()[]{}\"'`"
max_route_token_length = 24


def _is_valid_route_token(token):
    """判断 Token 是否可以作为 shallow_tree 的路由常量词。"""
    token = str(token).strip()
    # 'None' 是内部路由哨兵，不能注册成真实浅层桶。
    if not token or token == 'None' or '<*>' in token:
        return False

    token = token.lower().strip(route_token_edge_punctuation)
    if not token or len(token) > max_route_token_length:
        return False

    # 两位十六进制字节不作为路由键
    if re.fullmatch(r'[0-9a-fA-F]{2}', token):
        return False

    # 只要包含数字，一律排除
    if any(ch.isdigit() for ch in token):
        return False

    if token in route_stopwords:
        return False

    return any(ch.isalpha() for ch in token)


def _sequence_similarity_details(template_seq, input_seq, route_key=None, route_pos=None):
    """按位置计算相似度，并严格校验路由词第一次出现的位置。

    route_pos 使用 0-based 下标。route_key 在模板/历史路径中可以已被泛化为
    纯通配符，但新输入必须在 route_pos 处第一次出现 route_key。
    """
    if len(template_seq) != len(input_seq):
        return -1.0, 0, 0, 0, 0

    effective_route_pos = route_pos

    if route_key is not None:
        # 只有模板仍保留 route_key 时，才允许从模板恢复位置；不再退化为
        # "只要日志任意位置出现 route_key 就算命中"。
        if effective_route_pos is None:
            try:
                effective_route_pos = template_seq.index(route_key)
            except ValueError:
                return -1.0, 0, 0, 0, 0

        if not isinstance(effective_route_pos, int):
            return -1.0, 0, 0, 0, 0
        if effective_route_pos < 0 or effective_route_pos >= len(input_seq):
            return -1.0, 0, 0, 0, 0

        # 输入日志必须在 route_pos 处第一次出现该常量词。
        try:
            input_first_pos = input_seq.index(route_key)
        except ValueError:
            return -1.0, 0, 0, 0, 0
        if input_first_pos != effective_route_pos:
            return -1.0, 0, 0, 0, 0

        # 模板/历史路径若仍保留 route_key，其第一次出现位置也必须一致。
        # 若该位置已被泛化，只接受纯通配符，不接受其他固定词。
        try:
            template_first_pos = template_seq.index(route_key)
        except ValueError:
            template_first_pos = None

        if template_first_pos is not None and template_first_pos != effective_route_pos:
            return -1.0, 0, 0, 0, 0

        anchor_token = template_seq[effective_route_pos]
        if anchor_token != route_key and not _is_pure_wildcard(anchor_token):
            return -1.0, 0, 0, 0, 0

    sim_tokens = 0
    num_of_para = 0
    matched_non_anchor = 0
    valid_non_anchor = 0

    for pos, (token1, token2) in enumerate(zip(template_seq, input_seq)):
        if _is_pure_wildcard(token1):
            num_of_para += 1
            continue

        is_anchor_pos = (effective_route_pos is not None and pos == effective_route_pos)
        if not is_anchor_pos:
            valid_non_anchor += 1

        if token1 == token2:
            sim_tokens += 1
            if not is_anchor_pos:
                matched_non_anchor += 1

    total_tokens = len(template_seq)
    similarity = float(sim_tokens) / total_tokens if total_tokens > 0 else 0.0
    return similarity, num_of_para, total_tokens, matched_non_anchor, valid_non_anchor


# 轻量归一化正则：仅替换数字序列，用于预处理前的 Level-1 候选预筛
_light_digit_re = re.compile(r'\d+')


def _correct_template_with_anchor(path, route_key=None, route_pos=None):
    """执行后处理，但用哨兵保护路由锚点，避免被赋值规则泛化。"""
    tokens = list(path)
    if (
        route_key is None
        or route_pos is None
        or route_pos < 0
        or route_pos >= len(tokens)
    ):
        return correct_single_template(' '.join(tokens)), None

    anchor_token = tokens[route_pos]
    if anchor_token != route_key and not _is_pure_wildcard(anchor_token):
        return correct_single_template(' '.join(tokens)), None

    # 哨兵必须以赋值规则值字符类([a-zA-Z0-9_./])之外的字符开头并贯穿整个哨兵:
    # 否则 `key= 锚点` 形态会被 postprocessing 的 `=\s[...]+ → = <*>` 规则吞掉
    # (route_key='TX' 全量崩溃, 见 runs_optimization/anchor_firstpos_P0_P2_full/crash_report.md)。
    sentinel = '~~PIPLUP~ROUTE~ANCHOR~7F3A~~'
    joined = ' '.join(tokens)
    while sentinel in joined:
        sentinel += '~'
    tokens[route_pos] = sentinel

    corrected = correct_single_template(' '.join(tokens))
    corrected_tokens = corrected.split()
    if sentinel not in corrected_tokens:
        raise RuntimeError(
            'Postprocessing removed the protected route-anchor sentinel: '
            f'route_key={route_key!r}, route_pos={route_pos}'
        )

    output_pos = corrected_tokens.index(sentinel)
    corrected_tokens[output_pos] = route_key
    return ' '.join(corrected_tokens), output_pos

path_delimiters = {  # delimiters used by the existing Head extraction logic
        ' ', ',', '!', ';', ':',
        '=', '|', '"', "'", '+', '.',
        '[', ']', '(', ')', '{', '}', '_'
    }

# Tail 只保留尾部结构性标点，不把开括号、等号、竖线、加号、下划线等
# 误认为尾部闭合结构。注意：'>' 需要结合 <*> span 判断，不能保留通配符内部的字符。
TAIL_DELIMITERS = {'.', ',', ';', ':', ')', ']', '}', '>', '"', "'"}


def _structure_aware_merge(t1, t2, delimiters):
    """
    基于前缀锚定的结构感知合并。

    合并规则：
    1. 如果 t1 == t2，直接返回。
    2. 如果已有通配模板能够覆盖另一 Token：
       - head 存在字母锚点：保留已有模板。
       - head 不存在字母锚点：退化为 <*>。
    3. 计算 LCP，提取公共前缀 head。
    4. 计算 LCS，从公共后缀中提取末尾连续的结构性标点作为 tail；
       扫描遇到 <*> 内部字符时立即停止。
    5. head 无字母锚点但 tail 非空时，尝试保留 <*> + tail，并执行覆盖校验。
    6. head 和 tail 均无可保留结构时，退化为 <*>。
    7. middle 不再提取，统一使用 <*>；常规分支仍执行长度检查和覆盖校验。

    最终模板形式：
        head + <*> + tail
    """

    # ============================================================
    # 1. 完全相同，直接返回
    # ============================================================
    if t1 == t2:
        return t1

    # ============================================================
    # 2. 定义覆盖检查
    # ============================================================
    def covers(general, specific):
        return _template_pattern(general).fullmatch(specific) is not None

    # ============================================================
    # 3. 已有通配模板覆盖检查
    # ============================================================
    for general, specific in ((t1, t2), (t2, t1)):

        if '<*>' in general and covers(general, specific):

            # 只检查第一个 <*> 之前的公共前缀是否存在字母锚点。
            # 避免保留 <*>:<*>、<*>:foo<*>、<*>e 等无意义结构。
            existing_head = general.split('<*>', 1)[0]

            if any(ch.isalpha() for ch in existing_head):
                return general

            return '<*>'

    # ============================================================
    # 4. 计算最长公共前缀 LCP
    # ============================================================
    lcp_len = 0

    for c1, c2 in zip(t1, t2):
        if c1 != c2:
            break
        lcp_len += 1

    # ============================================================
    # 5. 提取公共前缀 head
    #    沿用原有逻辑，不修改下划线的处理方式
    # ============================================================
    head_end = -1

    for i in range(lcp_len - 1, -1, -1):
        if t1[i] in delimiters and t1[i] != '_':
            head_end = i
            break

    if head_end >= 0:

        for i in range(head_end + 1, lcp_len):

            if t1[i] == '_' and '_' in delimiters:

                if i < lcp_len - 1:
                    head_end = i

                break

    else:

        for i in range(lcp_len):

            if t1[i] in delimiters:
                head_end = i
                break

    head = t1[:head_end + 1]

    # ============================================================
    # 6. 计算最长公共后缀 LCS
    # ============================================================
    lcs_len = 0

    for c1, c2 in zip(reversed(t1), reversed(t2)):
        if c1 != c2:
            break
        lcs_len += 1

    # ============================================================
    # 7. 提取公共后缀 tail
    #    仅保留 TAIL_DELIMITERS 中末尾连续的结构标点；
    #    tail 必须完全位于 LCS 中，且不能进入 <*> 通配符区间。
    # ============================================================
    tail = ''

    if lcs_len:
        common_suffix_start = len(t1) - lcs_len
        tail_start = len(t1)

        # 记录两侧 <*> 的字符区间，避免把通配符内部的 '>' 当作结构 Tail。
        wildcard_spans_t1 = [m.span() for m in re.finditer(r'<\*>', t1)]
        wildcard_spans_t2 = [m.span() for m in re.finditer(r'<\*>', t2)]
        suffix_length_offset = len(t2) - len(t1)

        for i in range(len(t1) - 1, common_suffix_start - 1, -1):
            # i 与 j 是 LCS 对齐后的两侧字符位置。任一侧进入 <*> 区间即停止。
            j = i + suffix_length_offset
            in_t1_wildcard = any(
                span_start <= i < span_end for span_start, span_end in wildcard_spans_t1
            )
            in_t2_wildcard = any(
                span_start <= j < span_end for span_start, span_end in wildcard_spans_t2
            )
            if in_t1_wildcard or in_t2_wildcard:
                break

            if t1[i] in TAIL_DELIMITERS:
                tail_start = i
            else:
                break

        if tail_start < len(t1):
            tail = t1[tail_start:]

    # ============================================================
    # 8. Head 字母锚点门控
    #    Head 无字母但 Tail 非空时，尝试保留 <*> + Tail；
    #    必须通过覆盖校验，否则仍退化为 <*>。
    # ============================================================
    if not any(ch.isalpha() for ch in head):
        if tail:
            result = '<*>' + tail
            if all(covers(result, token) for token in (t1, t2)):
                return result
        return '<*>'

    # ============================================================
    # 9. 长度检查（常规 Head 分支沿用原逻辑）
    #    head + tail 不应覆盖较短 Token 的全部内容
    # ============================================================
    if len(head) + len(tail) >= min(len(t1), len(t2)):
        return '<*>'

    # ============================================================
    # 10. 生成最终模板
    #     middle 不再进行提取，统一泛化为 <*>
    # ============================================================
    result = head + '<*>' + tail

    # ============================================================
    # 11. 覆盖校验
    #     必须同时覆盖两个原始 Token
    # ============================================================
    if not all(
        covers(result, token)
        for token in (t1, t2)
    ):
        return '<*>'

    return result


class Logcluster:
    def __init__(self, logTemplate='', logIDL=None, br_thresh=2):
        self.logTemplate = logTemplate
        if logIDL is None:
            logIDL = []
        self.logIDL = logIDL
        self.pathList = [logTemplate]
        self.templateList = [correct_single_template(' '.join(logTemplate))]
        self.br_thresh = br_thresh
        self.hit_time = 1

        # 路由锚点是簇元数据，不写入原始输入；但会保护 logTemplate/pathList/templateList 对应位置。
        # route_pos 使用 0-based 下标，重复常量词一律取第一次出现的位置。
        self.route_key = None
        self.route_pos = None

        # None 阶段的稳定路由证据：所有已接收日志都必须含有同一 Token，
        # 且首次出现位置相同。只记录证据，不保护或改变模板泛化。
        self.route_candidates = {}
        for pos, token in enumerate(logTemplate):
            if _is_valid_route_token(token) and token not in self.route_candidates:
                self.route_candidates[token] = pos
        self.route_evidence_complete = True

    def observe_none_route(self, seq):
        """把每一条实际归入 None 簇的日志纳入稳定位置证据。"""
        if self.route_key is not None or not self.route_evidence_complete:
            return
        first_positions = {}
        for pos, token in enumerate(seq):
            first_positions.setdefault(token, pos)
        self.route_candidates = {
            key: pos
            for key, pos in self.route_candidates.items()
            if first_positions.get(key) == pos
        }

    # Check whether template1 can describe template2 (template2 can be merged into template1)
    @staticmethod
    def templateMatches(template1, template2):
        return _template_pattern(template1).fullmatch(template2) is not None

    def _ensure_route_anchor(self, repair_wildcards=True):
        """校验簇内锚点位置；旧路径在该位置已泛化时，可依据簇元数据恢复。"""
        if self.route_key is None:
            return True, False

        pos = self.route_pos
        if not isinstance(pos, int) or pos < 0:
            return False, False

        sequences = [self.logTemplate] + list(self.pathList)
        repair_targets = []
        for seq in sequences:
            if pos >= len(seq):
                return False, False

            try:
                first_pos = seq.index(self.route_key)
            except ValueError:
                first_pos = None
            if first_pos is not None and first_pos != pos:
                return False, False

            token = seq[pos]
            if token == self.route_key:
                continue
            if repair_wildcards and _is_pure_wildcard(token):
                repair_targets.append(seq)
            else:
                return False, False

        # 先完整校验，再统一修复，避免中途失败留下半修改状态。
        for seq in repair_targets:
            seq[pos] = self.route_key
        return True, bool(repair_targets)

    def _correct_path_template(self, path):
        return _correct_template_with_anchor(
            path,
            route_key=self.route_key,
            route_pos=self.route_pos
        )[0]

    def _anchor_template_position(self):
        """返回后处理后锚点在 template.split() 中的位置。"""
        if self.route_key is None or self.route_pos is None:
            return None
        _, output_pos = _correct_template_with_anchor(
            self.logTemplate,
            route_key=self.route_key,
            route_pos=self.route_pos
        )
        return output_pos

    def rebuild_template_list(self):
        """根据 pathList 重建模板，并在后处理阶段保护路由锚点。"""
        self.templateList = [self._correct_path_template(path) for path in self.pathList]
        new_list = [True for _ in self.templateList]
        for i, t1 in enumerate(self.templateList):
            if not new_list[i]:
                continue
            for j in range(i + 1, len(self.templateList)):
                t2 = self.templateList[j]
                if self.templateMatches(t2, t1):
                    new_list[i] = False
                    break
                if self.templateMatches(t1, t2):
                    new_list[j] = False
        self.templateList = [item for i, item in enumerate(self.templateList) if new_list[i]]

    # Check whether template1 can describe template2 (template2 can be merged into template1)
    def seqSimilarity(self, seq1, seq2):
        """pathList 满载时选择合并 target；锚点严格按第一次出现位置校验。"""
        anchor_similarity, _, _, _, _ = _sequence_similarity_details(
            seq1,
            seq2,
            route_key=getattr(self, 'route_key', None),
            route_pos=getattr(self, 'route_pos', None)
        )

        if anchor_similarity < 0:
            return anchor_similarity
        if not seq1:
            return 0.0

        # 保留 C1：位置相等，或历史路径 Token（seq1）包含 <*>，均计分。
        return sum(
            1 for t1, t2 in zip(seq1, seq2)
            if t1 == t2 or '<*>' in t1
        ) / len(seq1)

    def updateSequence(self, seq):
        # 有路由锚点的簇，所有新日志必须在同一位置第一次出现 route_key。
        if self.route_key is not None:
            if self.route_pos is None:
                raise RuntimeError('Routed cluster has route_key but no route_pos.')
            try:
                input_first_pos = seq.index(self.route_key)
            except ValueError:
                raise RuntimeError('Input sequence does not contain the cluster route_key.')
            if input_first_pos != self.route_pos:
                raise RuntimeError('Input sequence route_key first occurrence does not match route_pos.')

            anchor_ok, repaired = self._ensure_route_anchor(repair_wildcards=True)
            if not anchor_ok:
                raise RuntimeError('Cluster history conflicts with its route anchor.')
            if repaired:
                self.rebuild_template_list()

        # 严格正则覆盖校验：已有任一模板能完整覆盖新日志，则不新增 path。
        seq_str = ' '.join(seq)
        is_covered = False
        for template in self.templateList:
            if self.templateMatches(template, seq_str):
                is_covered = True
                break

        if is_covered:
            return False

        if len(self.pathList) < self.br_thresh:
            self.pathList.append(list(seq))
        else:
            max_sim, target = -1.0, None
            for path in self.pathList:
                sim = self.seqSimilarity(path, seq)
                if sim > max_sim:
                    max_sim = sim
                    target = path

            if target is None:
                raise RuntimeError(
                    'No path in pathList is compatible with the matched cluster route anchor.'
                )

            for pos, (t1, t2) in enumerate(zip(target, seq)):
                # 路由位置是簇级不变量，不参与结构泛化。
                if self.route_key is not None and pos == self.route_pos:
                    for path in self.pathList:
                        path[pos] = self.route_key
                    continue

                if t1 != t2:
                    var = _structure_aware_merge(t1, t2, path_delimiters)
                    for path in self.pathList:
                        var = _structure_aware_merge(var, path[pos], path_delimiters)
                    for path in self.pathList:
                        path[pos] = var

        # 清理重复路径，保持确定性排序。
        unique_tuples = sorted(set(tuple(path) for path in self.pathList))
        self.pathList = [list(item) for item in unique_tuples]

        if self.route_key is not None:
            anchor_ok, repaired = self._ensure_route_anchor(repair_wildcards=True)
            if not anchor_ok:
                raise RuntimeError('Path merge damaged the cluster route anchor.')

        self.rebuild_template_list()
        return True


class LogParser:
    def __init__(self, log_format, module_name, indir='./', outdir='./result/',
                 br_thresh=5, update_population=385, sim_thresh='default', keep_para=False, print_info=False,
                 use_cache=False, cache_path=None, use_template_cache=True, debug=False,
                 min_non_anchor_matches=1):

        """
        Attributes
        ----------
            rex : regular expressions used in preprocessing (step1)
            path : the input path stores the input log file name
            st : similarity threshold
            maxChild : max number of children of an internal node
            logName : the name of the input file containing raw log messages
            savePath : the output path stores the file containing structured logs
        """
        self.path = indir
        if sim_thresh == 'default':
            self.st_dict = {
                1: 1,
                2: (2-1)/2,
                3: (3-1)/3,
                4: (4-1)/4,
                5: (5-2)/5, 
                6: (6-2)/6, 
                7: (7-3)/7,
                8: (8-3)/8,
                9: (9-3)/9,
                'others': 0.5
            }
        else:
            try:
                self.st_dict = {'others': float(sim_thresh)}
            except (ValueError, TypeError):
                raise ValueError("sim_thresh must be 'default' or a float value.")

        self.module_name = module_name
        self.use_cache = use_cache

        if cache_path is None:
            project_root = GlobalConfig().get_project_root()
            persistence_dir = os.path.join(project_root, 'config', 'persistence')
            # 按照 {module}_piplup_cache.pkl 规范组装文件名
            self.cache_path = os.path.join(persistence_dir, f"{self.module_name}_piplup_cache.pkl")
        else:
            self.cache_path = cache_path

        # 如果启用了缓存但目录不存在，则在初始化阶段建立物理目录树
        if self.use_cache:
            os.makedirs(os.path.dirname(os.path.abspath(self.cache_path)), exist_ok=True)

        self.logName = None
        self.savePath = outdir
        self.df_log = None
        self.update_population = update_population
        self.log_format = log_format
        self.keep_para = keep_para
        self.commonword_list = None
        # None: length -> clusters; 路由桶: key -> length -> first_pos -> clusters
        self.storage_tree = {'None':{}}
        self.shallow_tree = {'None':[]}
        self._route_priority = {}
        self.br_thresh = br_thresh
        self.print_info = print_info
        # 有路由锚点的候选簇，除路由位置外，若模板还有固定 Token，至少要求命中该数量的固定位置。
        # 若模板除路由锚点外已没有有效固定位置，则不额外施加该约束。
        self.min_non_anchor_matches = max(0, int(min_non_anchor_matches))

        # 新增缓存属性
        self.logCluL = []  # 提升为全局实例变量，维护全生命周期聚类簇
        self.unsaved_updates = 0  # 状态变更计数器，用于限流写盘
        # CRC32 模板缓存：预处理后日志消息 → 模板字符串的 O(1) 快速路径
        self.use_template_cache = use_template_cache
        self.template_cache = {}
        # 轻量归一化缓存：预处理前用数字替换做 CRC32，预筛可能命中的簇候选
        self.light_cache = {}
        # 初始化时执行且仅执行一次加载
        if self.use_cache:
            self.load_cache()
        self.debug = debug

    @staticmethod
    def _infer_cluster_route_pos(cluster, route_key):
        """从 logTemplate/pathList 恢复 route_key 第一次出现的位置；证据冲突则返回 None。"""
        sequences = [getattr(cluster, 'logTemplate', [])]
        sequences.extend(getattr(cluster, 'pathList', []) or [])

        positions = set()
        for seq in sequences:
            try:
                positions.add(seq.index(route_key))
            except ValueError:
                continue

        if len(positions) != 1:
            return None
        return next(iter(positions))

    @staticmethod
    def _cluster_route_position_consistent(cluster, route_key, route_pos):
        """检查模板和历史路径是否与簇级 route_key/route_pos 一致。"""
        if not isinstance(route_pos, int) or route_pos < 0:
            return False

        sequences = [getattr(cluster, 'logTemplate', [])]
        sequences.extend(getattr(cluster, 'pathList', []) or [])
        if not sequences:
            return False

        for seq in sequences:
            if route_pos >= len(seq):
                return False

            try:
                first_pos = seq.index(route_key)
            except ValueError:
                first_pos = None

            if first_pos is not None and first_pos != route_pos:
                return False

            token = seq[route_pos]
            if token != route_key and not _is_pure_wildcard(token):
                return False

        return True

    def _recover_cluster_route_anchor(self, cluster, route_key):
        """恢复单个簇的路由锚点；证据不完整或冲突时返回 False。"""
        if not _is_valid_route_token(route_key):
            cluster.route_key = None
            cluster.route_pos = None
            return False

        try:
            stored_pos = getattr(cluster, 'route_pos', None)
            if (
                stored_pos is not None
                and self._cluster_route_position_consistent(
                    cluster, route_key, stored_pos
                )
            ):
                route_pos = stored_pos
            else:
                route_pos = self._infer_cluster_route_pos(cluster, route_key)

            if (
                route_pos is None
                or not self._cluster_route_position_consistent(
                    cluster, route_key, route_pos
                )
            ):
                raise ValueError('route_pos is missing or inconsistent')

            cluster.route_key = route_key
            cluster.route_pos = route_pos
            anchor_ok, changed = cluster._ensure_route_anchor(repair_wildcards=True)
            if not anchor_ok:
                raise ValueError('cluster history conflicts with route anchor')

            expected_template_pos = cluster._anchor_template_position()
            templates_ok = (
                expected_template_pos is not None
                and all(
                    self._template_preserves_anchor(
                        template, cluster, expected_pos=expected_template_pos
                    )
                    for template in cluster.templateList
                )
            )

            if changed or not templates_ok:
                cluster.rebuild_template_list()
                expected_template_pos = cluster._anchor_template_position()
                templates_ok = (
                    expected_template_pos is not None
                    and all(
                        self._template_preserves_anchor(
                            template, cluster, expected_pos=expected_template_pos
                        )
                        for template in cluster.templateList
                    )
                )
                if not templates_ok:
                    raise ValueError('templateList does not preserve route anchor')

            return True

        except Exception:
            # 单簇恢复失败只影响当前簇；调用方会将它放入 None 桶。
            cluster.route_key = None
            cluster.route_pos = None
            return False

    def _restore_route_anchors_from_tree(self):
        """恢复路由锚点；非法桶或单簇恢复失败时，将对应簇降级到 None。"""
        source_tree = self.shallow_tree or {}
        restored_tree = {'None': []}
        assigned = set()
        invalid_bucket_clusters = 0
        failed_recovery_clusters = 0

        # shallow_tree 的桶归属是 route_key 的权威来源。
        # 先构建新树，避免遍历过程中直接修改原字典。
        for bucket_key, clusters in source_tree.items():
            for cluster in clusters:
                if cluster in assigned:
                    continue
                assigned.add(cluster)

                if bucket_key == 'None':
                    cluster.route_key = None
                    cluster.route_pos = None
                    restored_tree['None'].append(cluster)
                    continue

                # 旧缓存中可能残留新版规则不再允许的路由词（例如含数字的词）。
                if not _is_valid_route_token(bucket_key):
                    cluster.route_key = None
                    cluster.route_pos = None
                    restored_tree['None'].append(cluster)
                    invalid_bucket_clusters += 1
                    continue

                if self._recover_cluster_route_anchor(cluster, bucket_key):
                    restored_tree.setdefault(bucket_key, []).append(cluster)
                else:
                    restored_tree['None'].append(cluster)
                    failed_recovery_clusters += 1

        # 兼容不在 shallow_tree 列表中的历史簇对象：仍恢复其元数据，
        # 但不擅自改变其原有索引归属。
        for cluster in self.logCluL:
            if cluster in assigned:
                continue
            if not hasattr(cluster, 'route_key'):
                cluster.route_key = None
            if not hasattr(cluster, 'route_pos'):
                cluster.route_pos = None

            route_key = cluster.route_key
            if route_key is None:
                cluster.route_pos = None
            elif not _is_valid_route_token(route_key):
                cluster.route_key = None
                cluster.route_pos = None
                invalid_bucket_clusters += 1
            elif not self._recover_cluster_route_anchor(cluster, route_key):
                failed_recovery_clusters += 1

        self.shallow_tree = restored_tree

        if invalid_bucket_clusters or failed_recovery_clusters:
            logger.warning(
                '[PIPLUP Cache] Route index recovery completed: '
                'invalid_route_clusters=%d, failed_anchor_recovery=%d; '
                'cache retained; failed indexed clusters were moved to the None bucket.',
                invalid_bucket_clusters,
                failed_recovery_clusters,
            )

    def _rebuild_position_index(self):
        """shallow_tree 是簇归属的权威来源；按三级索引重建 storage_tree。"""
        tree = {'None': {}}
        for key, clusters in self.shallow_tree.items():
            if key == 'None':
                for cluster in clusters:
                    cluster.route_key = None
                    cluster.route_pos = None
                    length = len(cluster.logTemplate)
                    tree['None'].setdefault(length, []).append(cluster)
                continue
            tree.setdefault(key, {})
            for cluster in clusters:
                pos = getattr(cluster, 'route_pos', None)
                if (
                    not isinstance(pos, int)
                    or not self._cluster_route_position_consistent(cluster, key, pos)
                ):
                    raise ValueError(
                        f'Cannot build route index for key={key!r}; '
                        'route_pos is missing or inconsistent. Cold-start rebuild required.'
                    )
                length = len(cluster.logTemplate)
                tree[key].setdefault(length, {}).setdefault(pos, []).append(cluster)
        self.storage_tree = tree

    def load_cache(self):
        """加载持久化簇；旧两级索引转换为三级索引并作保守兼容。"""
        logger.debug("Loading previous parsing tree...")
        if os.path.exists(self.cache_path) and os.path.getsize(self.cache_path) > 0:
            try:
                with open(self.cache_path, 'rb') as f:
                    cache_data = pickle.load(f)

                old_version = cache_data.get('tree_index_version') != 2
                self.shallow_tree = cache_data['shallow_tree']
                self.logCluL = cache_data['logCluL']
                self.template_cache = cache_data.get('template_cache', {})
                self.light_cache = cache_data.get('light_cache', {})

                # 旧缓存只保留有限 pathList，无法证明所有原始成员的稳定位置。
                # 因此旧 None 簇不自动晋升；建议实验时 cold start。
                for cluster in self.logCluL:
                    if not hasattr(cluster, 'route_candidates'):
                        cluster.route_candidates = {}
                        cluster.route_evidence_complete = False
                    if not hasattr(cluster, 'route_evidence_complete'):
                        cluster.route_evidence_complete = False

                self._restore_route_anchors_from_tree()
                self._rebuild_position_index()

                if old_version:
                    # 旧 CRC 映射跳过原树检索，转换路由结构后不沿用。
                    self.template_cache = {}
                    self.light_cache = {}
                    logger.warning(
                        'Converted legacy two-level PIPLUP index; old None clusters '
                        'lack full route evidence and will remain in None. '
                        'Use a cold start to evaluate None promotion.'
                    )

                for cluster in self.logCluL:
                    cluster.br_thresh = self.br_thresh
                    cluster.logIDL = []

                logger.debug('Loaded %d clusters from cache.', len(self.logCluL))
            except Exception as e:
                logger.exception('Cache load failed: %s. Degrading to empty cache.', e)
                self.storage_tree = {'None': {}}
                self.shallow_tree = {'None': []}
                self.logCluL = []
                self.template_cache = {}
                self.light_cache = {}
        else:
            logger.debug('Cache file %s is empty. Degrading to empty cache.', self.cache_path)
        # 保留原始浅层桶建立顺序，路由词优先级不变。
        valid_keys = (key for key in self.shallow_tree
                      if key != 'None' and _is_valid_route_token(key))
        self._route_priority = {key: rank for rank, key in enumerate(valid_keys)}

    def save_cache(self):
        """序列化：将当前解析树状态落盘"""
        logger.debug("Saving parsing tree...")
        if self.use_cache:
            os.makedirs(os.path.dirname(os.path.abspath(self.cache_path)), exist_ok=True)
            temp_path = self.cache_path + '.tmp'
            with open(temp_path, 'wb') as f:
                pickle.dump({
                    'tree_index_version': 2,
                    'storage_tree': self.storage_tree,
                    'shallow_tree': self.shallow_tree,
                    'logCluL': self.logCluL,
                    'template_cache': self.template_cache,
                    'light_cache': self.light_cache
                }, f)
            os.replace(temp_path, self.cache_path)
            self.unsaved_updates = 0  # 重置计数器

    @staticmethod
    def _compile_regex_patterns(templates: list) -> list:
        """
        统一编译聚类簇的正则匹配模式，隔离分词器产生的特征畸变
        """
        return [_template_pattern(template, raw=True) for template in templates]

    @staticmethod
    def _regex_match_log(content: str, template_patterns: list) -> int:
        """
        统一执行单行日志的正则比对
        返回: 命中模板在列表中的索引 index。若无命中，返回 -1。
        """
        clean_content = str(content).strip()
        for j, pattern in enumerate(template_patterns):
            if pattern.fullmatch(clean_content) is not None:
                return j
        return -1

    def treeSearch(self, seq):
        """已有路由按 key -> length -> first_pos 查找；None 仍只按长度。"""
        constant = self._find_first_constant(seq)
        seq_len = len(seq)
        if constant == 'None':
            candidates = self.storage_tree['None'].get(seq_len, [])
        else:
            route_pos = seq.index(constant)
            candidates = (
                self.storage_tree.get(constant, {})
                .get(seq_len, {})
                .get(route_pos, [])
            )
        ret_cluster, new_template = self.fastMatch(candidates, seq)
        return ret_cluster, constant, new_template

    def _find_first_constant(self, seq):
        """按 shallow_tree 既有 key 优先级选桶；同一 key 的位置由 seq.index() 取首次。"""
        priority = self._route_priority
        if not priority:
            return 'None'
        best = 'None'
        best_rank = len(priority)
        for token in seq:
            rank = priority.get(token)
            if rank == 0:
                return token
            if rank is not None and rank < best_rank:
                best, best_rank = token, rank
        return best

    def _cluster_route_matches(self, cluster, seq):
        """缓存快速路径必须满足桶优先级及 route_key 第一次出现位置。"""
        if not self._route_priority:
            return getattr(cluster, 'route_key', None) is None

        selected_constant = self._find_first_constant(seq)
        expected_route_key = None if selected_constant == 'None' else selected_constant
        cluster_route_key = getattr(cluster, 'route_key', None)

        if cluster_route_key != expected_route_key:
            return False
        if cluster_route_key is None:
            return True

        route_pos = getattr(cluster, 'route_pos', None)
        if route_pos is None or route_pos < 0 or route_pos >= len(seq):
            return False

        try:
            if seq.index(cluster_route_key) != route_pos:
                return False
        except ValueError:
            return False

        template_seq = getattr(cluster, 'logTemplate', [])
        if route_pos >= len(template_seq):
            return False
        try:
            template_first_pos = template_seq.index(cluster_route_key)
        except ValueError:
            template_first_pos = None
        if template_first_pos is not None and template_first_pos != route_pos:
            return False
        anchor_token = template_seq[route_pos]
        return anchor_token == cluster_route_key or _is_pure_wildcard(anchor_token)

    @staticmethod
    def _eligible_none_route_pos(cluster, route_key):
        """证明全体成员路由位置稳定；仅保留的 pathList 不足以单独证明。"""
        if not getattr(cluster, 'route_evidence_complete', False):
            return None
        pos = getattr(cluster, 'route_candidates', {}).get(route_key)
        if pos is None:
            return None
        if not LogParser._cluster_route_position_consistent(cluster, route_key, pos):
            return None
        return pos

    def _move_none_cluster(self, cluster, route_key, route_pos):
        """先完成锚点检查，再同步迁移两个索引，簇身份保持不变。"""
        cluster.route_key = route_key
        cluster.route_pos = route_pos
        anchor_ok, _ = cluster._ensure_route_anchor(repair_wildcards=True)
        if not anchor_ok:
            cluster.route_key = None
            cluster.route_pos = None
            return False
        cluster.rebuild_template_list()

        none_clusters = self.shallow_tree.setdefault('None', [])
        none_clusters.remove(cluster)
        self.shallow_tree.setdefault(route_key, []).append(cluster)

        seq_len = len(cluster.logTemplate)
        none_by_len = self.storage_tree.setdefault('None', {})
        none_len_bucket = none_by_len[seq_len]
        none_len_bucket.remove(cluster)
        if not none_len_bucket:
            none_by_len.pop(seq_len)

        destination = (
            self.storage_tree.setdefault(route_key, {})
            .setdefault(seq_len, {})
            .setdefault(route_pos, [])
        )
        destination.append(cluster)
        self.unsaved_updates += 1
        return True

    def _migrate_none_clusters(self, route_key=None):
        """原版批量晋升：已有路由优先，新路由其次，不确定的留 None。"""
        migrated = 0
        none_clusters = list(self.shallow_tree.get('None', []))

        # 第一轮：已有路由词按全局优先级选择唯一主路由。
        # 遍历簇内稳定词而非全量注册词，避免 O(None簇数 × 路由词总数)。
        for cluster in none_clusters:
            possible = sorted(
                (self._route_priority[key], key)
                for key in getattr(cluster, 'route_candidates', {})
                if key in self._route_priority
            )
            for _, existing_key in possible:
                pos = self._eligible_none_route_pos(cluster, existing_key)
                if pos is not None:
                    migrated += self._move_none_cluster(cluster, existing_key, pos)
                    break

        # 第二轮：只有尚无可用既有路由的 None 簇，才能使用新晋升词。
        if route_key is None or route_key in self._route_priority:
            return migrated
        eligible = []
        for cluster in list(self.shallow_tree.get('None', [])):
            pos = self._eligible_none_route_pos(cluster, route_key)
            if pos is not None:
                eligible.append((cluster, pos))
        if not eligible:
            return migrated

        # 新词只在确有可迁移簇时注册，追加到最低优先级。
        self.shallow_tree.setdefault(route_key, [])
        self.storage_tree.setdefault(route_key, {})
        self._route_priority[route_key] = len(self._route_priority)
        for cluster, pos in eligible:
            migrated += self._move_none_cluster(cluster, route_key, pos)
        return migrated

    @staticmethod
    def _stable_promotion_key(cluster):
        """从当前模板左到右选第一个有完整成员位置证据的词。"""
        if not getattr(cluster, 'route_evidence_complete', False):
            return None
        stable = getattr(cluster, 'route_candidates', {})
        return next(
            (token for token in cluster.logTemplate
             if _is_valid_route_token(token) and token in stable),
            None
        )

    def _maybe_promote_cached_none(self, cluster):
        """缓存命中不进入常规更新分支，必须单独处理周期晋升。"""
        if (
            cluster.route_key is None
            and self.update_population > 0
            and cluster.hit_time % self.update_population == 0
        ):
            self._migrate_none_clusters(self._stable_promotion_key(cluster))

    def addSeqToPrefixTree(self, logClust):
        seq_len = len(logClust.logTemplate)
        constant = self._find_first_constant(logClust.logTemplate)

        self.storage_tree.setdefault(constant, {})
        self.shallow_tree.setdefault(constant, []).append(logClust)
        if constant != 'None':
            route_pos = logClust.logTemplate.index(constant)
            logClust.route_key = constant
            logClust.route_pos = route_pos
            anchor_ok, _ = logClust._ensure_route_anchor(repair_wildcards=True)
            if not anchor_ok:
                raise RuntimeError('New cluster route anchor is inconsistent.')
            logClust.rebuild_template_list()
            self.storage_tree[constant].setdefault(seq_len, {}).setdefault(route_pos, []).append(logClust)
        else:
            logClust.route_key = None
            logClust.route_pos = None
            self.storage_tree['None'].setdefault(seq_len, []).append(logClust)
        return constant

    # seq1 is template; seq2 is the preprocessed input sequence.
    def seqDist(self, seq1, seq2, route_key=None, route_pos=None):
        return _sequence_similarity_details(
            seq1,
            seq2,
            route_key=route_key,
            route_pos=route_pos
        )

    def fastMatch(self, logClustL, seq):
        retLogClust = None

        maxSim = -1.0
        maxNumOfPara = -1
        maxClust = None

        for logClust in logClustL:
            route_key = getattr(logClust, 'route_key', None)
            route_pos = getattr(logClust, 'route_pos', None)

            # 旧缓存缺少 route_pos 时，只能在 logTemplate/pathList 证据一致时恢复；
            # 若无法恢复，直接跳过，不能由 seqDist 的模板局部推断绕过簇级冲突。
            if route_key is not None and route_pos is None:
                inferred_pos = self._infer_cluster_route_pos(logClust, route_key)
                if (
                    inferred_pos is None
                    or not self._cluster_route_position_consistent(
                        logClust, route_key, inferred_pos
                    )
                ):
                    continue
                logClust.route_pos = inferred_pos
                route_pos = inferred_pos

            curSim, curNumOfPara, validTokens, matchedNonAnchor, validNonAnchor = self.seqDist(
                logClust.logTemplate,
                seq,
                route_key,
                route_pos
            )

            # -1 表示 route_key / route_pos 不匹配，不能进入该簇。
            if curSim < 0:
                continue

            # 完全相同的预处理序列仍然直接命中，但必须先通过路由锚点校验。
            if logClust.logTemplate == seq:
                maxSim = 1.0
                maxNumOfPara = curNumOfPara
                maxClust = logClust
                break

            if len(seq) <= 0:
                continue

            # 有路由锚点且模板还存在其他固定位置时，至少要求命中指定数量的非锚点位置。
            # 避免仅凭 route_key 就把结构完全不同的日志吸收到同一簇。
            if (
                getattr(logClust, 'route_key', None) is not None
                and validNonAnchor > 0
                and matchedNonAnchor < self.min_non_anchor_matches
            ):
                continue

            # 恢复原始阈值口径：按输入序列长度取阈值（纯通配符计入长度）。
            threshold = self.st_dict.get(len(seq), self.st_dict['others'])
            if curSim < threshold:
                continue

            # 相似度平手时恢复原规则：优先选择纯通配符位置更多的候选簇。
            if curSim > maxSim:
                maxSim = curSim
                maxNumOfPara = curNumOfPara
                maxClust = logClust
            elif curSim == maxSim and maxClust is not None:
                if curNumOfPara > maxNumOfPara:
                    maxNumOfPara = curNumOfPara
                    maxClust = logClust

        new_template = seq
        if maxClust is not None:
            retLogClust = maxClust
            new_template = self.getTemplate(seq, retLogClust.logTemplate)

            # getTemplate 是逐位置泛化；路由锚点已经通过上方校验，必须恢复为常量词。
            route_key = getattr(retLogClust, 'route_key', None)
            route_pos = getattr(retLogClust, 'route_pos', None)
            if route_key is not None:
                if route_pos is None:
                    route_pos = self._infer_cluster_route_pos(retLogClust, route_key)
                    retLogClust.route_pos = route_pos
                if route_pos is None or seq.index(route_key) != route_pos:
                    raise RuntimeError('Matched cluster has an invalid first-occurrence route anchor.')
                new_template[route_pos] = route_key

        return retLogClust, new_template

    def getTemplate(self, seq1, seq2):
        assert len(seq1) == len(seq2)
        return [w1 if w1 == w2 else '<*>' for w1, w2 in zip(seq1, seq2)]
    
    def jaccardSimilarity(self, template1, template2):
        set1 = set([item for item in template1.split() if any(ch.isalnum() for ch in item)])
        set2 = set([item for item in template2.split() if any(ch.isalnum() for ch in item)])

        if len(set1.union(set2)) == 0: return 0
        return len(set1.intersection(set2))/len(set1.union(set2))

    @staticmethod
    def _template_preserves_anchor(template, cluster, expected_pos=None):
        """检查候选模板在后处理后的对应位置是否仍保留簇的 route_key。"""
        route_key = getattr(cluster, 'route_key', None)
        if route_key is None:
            return True

        if expected_pos is None:
            expected_pos = cluster._anchor_template_position()
        if expected_pos is None:
            return False

        tokens = template.split()
        try:
            actual_first_pos = tokens.index(route_key)
        except ValueError:
            return False
        return actual_first_pos == expected_pos

    def mergeTemplates(self, cluster, constant, oldTemplateList=None):
        if oldTemplateList is None:
            oldTemplateList = []

        # None 保留原版跨长度模板整理；已路由的簇不能跨长度/位置替换模板。
        if constant == 'None':
            cluster_list = self.shallow_tree.get('None', [])
        else:
            cluster_list = (
                self.storage_tree.get(constant, {})
                .get(len(cluster.logTemplate), {})
                .get(cluster.route_pos, [])
            )
        # 锚点位置计算包含模板后处理；每个候选簇只计算一次，避免放在模板双层循环内。
        anchor_positions = {
            id(log_clust): log_clust._anchor_template_position()
            for log_clust in cluster_list
        }
        if id(cluster) in anchor_positions:
            cluster_anchor_pos = anchor_positions[id(cluster)]
        else:
            cluster_anchor_pos = cluster._anchor_template_position()

        for i, t1 in enumerate(cluster.templateList):
            if t1 in oldTemplateList:
                continue
            if not self._template_preserves_anchor(
                t1, cluster, expected_pos=cluster_anchor_pos
            ):
                continue

            for logClust in cluster_list:
                logclust_anchor_pos = anchor_positions[id(logClust)]
                for j, t2 in enumerate(logClust.templateList):
                    if self.jaccardSimilarity(t1, t2) < 0.6:
                        continue

                    # t2 替换 cluster 的模板时，必须保留 cluster 自己的锚点。
                    if len(t1.split()) >= len(t2.split()):
                        if (
                            Logcluster.templateMatches(t2, t1)
                            and self._template_preserves_anchor(
                                t2, cluster, expected_pos=cluster_anchor_pos
                            )
                        ):
                            cluster.templateList[i] = t2
                            break

                    # t1 替换 logClust 的模板时，必须保留 logClust 自己的锚点。
                    if len(t1.split()) <= len(t2.split()):
                        if (
                            Logcluster.templateMatches(t1, t2)
                            and self._template_preserves_anchor(
                                t1, logClust, expected_pos=logclust_anchor_pos
                            )
                        ):
                            logClust.templateList[j] = t1

    def parse_list(self, log_list: list) -> list:
        """
        自定义接口：输入日志字符串列表，输出对应的日志模板列表

        优化1：去掉 DataFrame + iterrows，改为 range + list 索引直接访问
        """
        # 优化1：不再构建 DataFrame，直接使用 list
        total_lines = len(log_list)

        # 赋一个虚拟的 logName，防止原本的类属性在后续逻辑中引发 NoneType 异常
        self.logName = "memory_logs"
        if self.print_info:
            logger.debug(f"Total lines loaded from memory list: {total_lines}")

        # 记录解析时间（可选，便于算法性能评估）
        start_time = datetime.now()

        # 修改点 1：
        hit_clusters = set()  # 记录本批次涉及的聚类簇，缩小遍历域

        # 预初始化结果列表；所有行在批末使用最终模板统一生成输出
        log_templates = [""] * total_lines
        cache_hits = 0

        # 第二步，执行解析循环...(无改动)
        count = 0
        matched_types = set()
        use_sequence = []
        estimating = True

        def prepare_line(content):
            if estimating:
                return preprocess(content, estimation_stage=True)
            return preprocess(content, estimation_stage=False, use_sequence=use_sequence)

        # 以原文为键；缓存预处理返回值，分词后每行有独立列表，供 pathList 修改。
        if self.use_template_cache:
            prepare_line = lru_cache(maxsize=2048)(prepare_line)

        def tokens_for(content):
            nonlocal use_sequence
            prepared = prepare_line(content)
            if estimating:
                # 重放命中行的统计和规则顺序，与逐行调用的估计阶段保持一致。
                prepared, use_sequence, matched = prepared
                matched_types.update(matched)
            return prepared.split()

        for idx in range(total_lines):
            logID = idx + 1
            content = log_list[idx]

            # 第 2000 行之后固定预处理规则；放在缓存查找之前，避免缓存命中跳过阶段切换。
            if idx == 2000:
                use_sequence = [i for i in use_sequence if i in matched_types]
                estimating = False
                if self.use_template_cache:
                    prepare_line.cache_clear()

            logmessageL = None

            # ── Level 1: 轻量归一化 CRC32 缓存（预处理前） ──
            if self.use_template_cache:
                light = _light_digit_re.sub('0', content)
                light_crc = zlib.crc32(light.encode('utf-8')) & 0xffffffff
                cached_hit = None
                cached_clusters = self.light_cache.get(light_crc)
                if cached_clusters:
                    raw_content = str(content).strip()
                    for cluster in cached_clusters:
                        templates_c = cluster.templateList
                        if len(templates_c) == 1:
                            # 子串仅作快速预筛；最终仍用完整正则校验 Token 顺序和位置。
                            template = templates_c[0]
                            raw_match = (
                                all(p in raw_content for p in _literal_parts(template))
                                and _template_pattern(template, raw=True).fullmatch(raw_content) is not None
                            )
                        else:
                            template_patterns = self._compile_regex_patterns(templates_c)
                            raw_match = self._regex_match_log(raw_content, template_patterns) != -1

                        if not raw_match:
                            continue

                        # 估计阶段须收集规则。冻结后若存在有效桶，仍用真实预处理
                        # 结果验证当前桶及锚点；CRC 和数字归一化仅用来查候选。
                        if logmessageL is None and (estimating or self._route_priority):
                            logmessageL = tokens_for(content)

                        if not self._cluster_route_matches(cluster, logmessageL):
                            continue

                        cached_hit = cluster
                        break

                if cached_hit is not None:
                    if cached_hit.route_key is None:
                        # L1 缓存命中也必须记录真实输入，否则晋升位置证据会缺行。
                        if logmessageL is None:
                            logmessageL = tokens_for(content)
                        cached_hit.observe_none_route(logmessageL)
                    cached_hit.hit_time += 1
                    self._maybe_promote_cached_none(cached_hit)
                    cached_hit.logIDL.append(logID)
                    hit_clusters.add(cached_hit)
                    cache_hits += 1
                    continue

            # Add preprocess（若 Level-1 缓存校验时已经执行，则复用结果）
            if logmessageL is None:
                logmessageL = tokens_for(content)

            # ── Level 2: 预处理形式 CRC32 缓存 ──
            # 对预处理后的日志消息计算 CRC32，O(1) 查表命中簇引用后直接取当前模板
            if self.use_template_cache:
                crc = zlib.crc32(' '.join(logmessageL).encode('utf-8')) & 0xffffffff
                cached_cluster = self.template_cache.get(crc)
                if cached_cluster is not None and not self._cluster_route_matches(cached_cluster, logmessageL):
                    # 该 CRC 映射可能来自旧归属/碰撞，不能绕过新的位置锚点约束。
                    self.template_cache.pop(crc, None)
                    cached_cluster = None

                if cached_cluster is not None:
                    if cached_cluster.route_key is None:
                        cached_cluster.observe_none_route(logmessageL)
                    # 回填 light_cache：为同一 light form 后续行提供候选簇索引（仍需路由校验）
                    bucket = self.light_cache.setdefault(light_crc, [])
                    if cached_cluster not in bucket:
                        bucket.append(cached_cluster)
                    cached_cluster.hit_time += 1
                    self._maybe_promote_cached_none(cached_cluster)
                    cached_cluster.logIDL.append(logID)
                    hit_clusters.add(cached_cluster)
                    cache_hits += 1
                    continue

            matchCluster, first_constant, newTemplate = self.treeSearch(logmessageL)

            # Match no existing log cluster
            if matchCluster is None:
                newCluster = Logcluster(logTemplate=logmessageL, logIDL=[logID], br_thresh=self.br_thresh)
                self.logCluL.append(newCluster)  # 追加至全局类变量
                hit_clusters.add(newCluster)  # 记录本批次命中
                constant = self.addSeqToPrefixTree(newCluster)
                self.mergeTemplates(newCluster, constant)
                self.unsaved_updates += 1  # 变更计数器累加

            # Add the new log message to the existing cluster
            else:
                # Increase the hit time
                matchCluster.hit_time += 1
                oldTemplate = matchCluster.logTemplate
                matchCluster.logTemplate = newTemplate
                constant = first_constant
                # The template changed, update the list
                oldTemplateList = matchCluster.templateList.copy()
                matchCluster.logIDL.append(logID)
                hit_clusters.add(matchCluster)  # 记录本批次命中
                if first_constant == 'None':
                    matchCluster.observe_none_route(logmessageL)
                updated = matchCluster.updateSequence(logmessageL)

                # 保留原版的模板变化触发，补充路径更新/周期触发，
                # 避免缓存计数越过 update_population 后永久错过晋升。
                if first_constant == 'None' and (
                    oldTemplate != newTemplate
                    or updated
                    or (self.update_population > 0 and
                        matchCluster.hit_time % self.update_population == 0)
                ):
                    # 已有路由优先，新增候选词必须有稳定的成员位置证据。
                    self._migrate_none_clusters(self._stable_promotion_key(matchCluster))
                    constant = matchCluster.route_key or 'None'

                if updated:
                    self.mergeTemplates(matchCluster, constant, oldTemplateList)
                    self.unsaved_updates += 1  # 变更计数器累加

            # 缓存簇引用供后续重复日志 O(1) 快速命中
            if self.use_template_cache:
                cluster_ref = newCluster if matchCluster is None else matchCluster
                self.template_cache[crc] = cluster_ref
                # 同时存入轻量缓存（预处理前查表用）
                bucket = self.light_cache.setdefault(light_crc, [])
                if cluster_ref not in bucket:
                    bucket.append(cluster_ref)

            count += 1
            if self.print_info and (count % 1000 == 0 or count == total_lines):
                logger.debug('Processed {0:.1f}% of log lines.'.format(count * 100.0 / total_lines))


        # --- 第三步：重构输出侧，生成并返回模板列表 ---
        # 缓存命中行也已登记到簇中，统一使用批末 templateList 输出

        for logClust in hit_clusters:
            templates = logClust.templateList

            if len(templates) == 1:
                for logID in logClust.logIDL:
                    log_templates[logID - 1] = templates[0]
            else:
                # 调用公共方法生成正则
                template_patterns = self._compile_regex_patterns(templates)

                for logID in logClust.logIDL:
                    index = logID - 1
                    content = str(log_list[index])

                    # 调用公共方法执行比对
                    match_idx = self._regex_match_log(content, template_patterns)
                    if match_idx != -1:
                        log_templates[index] = templates[match_idx]
                    else:
                        # 兜底容错：如果极端情况下正则均未命中，默认赋予簇内第一个模板
                        log_templates[index] = templates[0]
                        if self.debug:
                            global_idx = self.logCluL.index(logClust)
                            logger.debug(f"No template matched for log: {content}")
                            logger.debug(f"          -> Assigned Cluster Index: E{global_idx:04d}")
                            logger.debug(f"          -> Candidate Templates in this cluster: {templates}")
                            logger.debug(f"          -> pathList length: {len(logClust.pathList)}")

            # 关键：本批次处理完毕后，强制清空该簇内的 LineId 挂载，释放游标，防止下一次流计算内存泄漏或错位
            logClust.logIDL = []

        if self.print_info:
            cache_info = f", cache_hits={cache_hits}/{total_lines}" if self.use_template_cache else ""
            logger.debug(f"Parsing done. [Time taken: {datetime.now() - start_time}{cache_info}]")

        # 策略化异步落盘：如果解析树发生了结构变动超过10000次，自动静默触发落盘一次
        if self.use_cache and self.unsaved_updates > 10000:
            self.save_cache()

        return log_templates
