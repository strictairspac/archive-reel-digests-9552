PROFILE = {'title': '帧灯底片·原卷检片优先编排',
 'direction': '检查段重排与损伤类别覆盖',
 'summary': '原始未剪辑电影胶卷的保护室需在有限灯箱运转时间里复查接片与齿孔等不同损伤；值班交接将截止日和风险写回，已完成段及时从待查编排消失。',
 'object': '原始胶卷检片段、接片风险、到期日和损伤机制',
 'outcome': '检查时长内兼顾紧迫度与损伤类别覆盖的原卷复查编排单',
 'workflow': ['08:40 打开原卷 REEL-A9 待检查登记。',
              '输入本班六十秒灯箱预算。',
              '按风险、期限和损伤类别联合作业选择。',
              '记录现场检查结论及完成日。',
              '重新生成本班未完成片段列表。']}

RECORDS = [{'id': 'FR-100',
  'reel': 'REEL-A9',
  'start': 120,
  'duration': 30,
  'deadline': 12,
  'splice_risk': 85,
  'mechanism': 'splice',
  'state': 'pending',
  'revision': 1},
 {'id': 'FR-101',
  'reel': 'REEL-A9',
  'start': 300,
  'duration': 30,
  'deadline': 14,
  'splice_risk': 75,
  'mechanism': 'splice',
  'state': 'pending',
  'revision': 1},
 {'id': 'FR-102',
  'reel': 'REEL-A9',
  'start': 760,
  'duration': 30,
  'deadline': 10,
  'splice_risk': 70,
  'mechanism': 'perforation',
  'state': 'pending',
  'revision': 1},
 {'id': 'FR-103',
  'reel': 'REEL-A9',
  'start': 900,
  'duration': 90,
  'deadline': 12,
  'splice_risk': 100,
  'mechanism': 'emulsion',
  'state': 'checked',
  'revision': 1}]

POLICY = {'urgency_window': 10, 'diversity_bonus': 200}

OTHER_POLICY = {'urgency_window': 10, 'diversity_bonus': 250}

DEMOS = [({'reel': 'REEL-A9', 'day': 10, 'seconds': 60, 'limit': 2}, 'FR-100'),
 ({'reel': 'REEL-A9', 'day': 10, 'seconds': 30, 'limit': 2}, 'FR-100'),
 ({'reel': 'MISSING', 'day': 10, 'seconds': 60, 'limit': 2}, None)]

COMMANDS = {'confirm_inspection': '登记真实检查结论。', 'reprioritize_segment': '修订待查项的接片风险和期限。',
            'handover_sheet': '读取两版完成率精确差值、正负、胜出版本与该版卷号（张数与差值同一快照）。',
            'handover_receipt': '确认片段完工回执；回执号幂等、重试不重复计数，晚到记录仍归订单原版本。',
            'handover_round': '创建或钉住交班轮次快照，同一轮两个终端读到完全相同的版本读数。',
            'handover_benchmark': '四终端各取十次，统计 40 次取单耗时的第 95 百分位。',
            'handover_story': '按题面时间线自检 2001/2000 对账、一秒翻转与两秒后双取单一致。'}


WALKTHROUGH = {'dirty_status': 400, 'dirty_items': 0, 'expected_top': 'FR-101'}
