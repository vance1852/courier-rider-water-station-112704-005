# 设备资料

devices.json 是端点及设备能力，policy.json 是现场已有合同，observations.ndjson 每行是一条合成原始记录。seq 连续递增表示回放顺序，独立于实际发生时间。device 表示事件来源，kind 是类型，refs 是先前观测的序号。

回放端只在回环地址侦听。GET /devices 返回设备表。GET /observations?after=0&limit=16 返回游标之后的记录。POST /intents 以 JSON 接收 device、id 和 action。202 表示回放通道收到命令，实际设备动作以原始观测为依据。

filter 绑定滤芯号与设备安装期。counter 的 epoch 区分流量计复位，数值为累计脉冲，计数回卷上限见设备表。valve 只有 actual 能说明当前出水口，receipt 字段表示接收状态。drain_hold 是排水探头可证的实际排放区间。没有分表时整支路数值和其他台分流是不同证据，按保证的范围计入，阀门新位置不能倒推解释旧滚动计数。pressure 低于要求的区间不能冲洗。customer 供水和 flush 动作可以并行，仅在实际分流能满足各合同的情况下。
