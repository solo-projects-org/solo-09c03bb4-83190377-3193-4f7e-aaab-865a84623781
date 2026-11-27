"""兼容性别名模块：试装能力的可能导入路径之一。"""
from .engine import (evaluate_arrangements, evaluate_triples,
                     arrangement_slots, complement_code)
from .fitting import *  # noqa: F401,F403
from .fitting import (build_case_inputs, find_fittings, get_session,
                      new_token, normalize_choice, parse_total,
                      preview_parsed, save_session, session_candidates)

# 常见别名
evaluate_fittings = find_fittings
find_arrangements = find_fittings
trial_fit = find_fittings
