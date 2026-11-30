"""第一阶段统一黑盒入口。使用本轮锁定工件和已有的单次评估回执。"""

if __package__:
    from .eval_phase1_kpi import main
else:
    from eval_phase1_kpi import main

if __name__ == '__main__':
    raise SystemExit(main())
