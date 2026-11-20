#ifndef __COMMUNICATION_H__
#define __COMMUNICATION_H__

#include "my_main.h"

typedef uint8_t(*CmdFunc)(const uint8_t *p);
// 一条动作命令的登记表项
struct CMD_ITEM
{
    CmdFunc func;                  // 处理函数指针
    const VALUE_TYPE *data_type;   // 输入字段类型表（无参时可为nullptr）
    const char *const *field_name; // 输入字段中文名表（无参时可为nullptr）
    uint8_t field_count;           // 输入字段个数 <8
    const char *name;              // 命令中文名，目录帧与诊断用
    uint8_t tag;                   // tag位域：bit6~4参数个数 bit3~0特化命令（bit7恒0，发送时自动置位）
    const void *ranges;            // 取值范围：按字段顺序紧凑排列的{min1,max1,min2,max2,...}

    static constexpr uint8_t if_range = 0b10000000u; // bit7：本帧是否附带取值范围
    enum Spec : uint8_t
    {
        normal = 0, // 普通命令
        stop,       // 停车命令
    };
    constexpr CMD_ITEM(CmdFunc f, const VALUE_TYPE *type, const char *const *fld_nm,
                       uint8_t count, const char *nm, Spec spc = normal, const void *rgs = nullptr)
        : func(f), data_type(type), field_name(fld_nm), field_count(count), name(nm),
        tag((uint8_t)((get_low(count, 3) << 4) | get_low((uint8_t)spc, 4))), ranges(rgs)
    {
    }
};

// 一条按键表项（0x03 目录 / 0x06 事件共用）。聚合初始化，表行必须给齐四项。
struct KEY_ITEM
{
    const char *name;     // 上位机显示名（UTF-8，1~16 字节）
    void (*on_press)();   // 按下：level 由 false 变 true
    void (*on_release)(); // 抬起：level 由 true 变 false（含掉线强制释放）
    bool level;           // 当前电平：true=按下；只由 Key_Event 差分与掉线强制释放改写
};

class USB_Comm
{
public:
    // ---------- 通用响应帧（Response）的 status 字节 ----------
    // 帧: A5 | Response | L | 原话cmd | status | 附加段 | 原话payload | XOR
    enum RespStatus : uint8_t
    {
        ok = 0x00,                    // OK（无 info 段）
        // 0x01~0x3F 需补发+串类
        retry = 0x40,                 // 需补发·通用
        xor_error,                   // 需补发·校验失败
        // 0x40~0x5F 需补发+内定err·无info
        retry_info = 0x60,            // 需补发·有info，长度 = (低5位)+1 字节
        // 0x60~0x7F 有info，长度 = (低5位)+1
        ok_info = 0x80,               // OK + len 1B + 附加串信息
        // 0x81~0xBF 明确拒绝+串类
        reject = 0xC0,                // 拒绝·通用
        index_error,                 // 拒绝·下标超表
        busy,                        // 拒绝·忙
        cmd_unknown,                 // 拒绝·命令字未注册
        // 0xC0~0xDF 拒绝+内定err·无info
        reject_info = 0xE0,           // 拒绝·有info，长度 = (低5位)+1 字节
        // 0xE0~0xFF 有info，长度 = (低5位)+1
    };

private:
    // 命令字与上位机共用统一编号：四张目录对压在 0~3 连续，请求帧与上行目录帧同号。
    enum Cmd_Post
    {
        Post_Tunable_Directory = 0x00, // [index 1B][数据类型 1B][tag 1B][名称长度 1B][名称][单位长度 1B][单位][当前值?B取决于type]
        Post_Monitor_Directory = 0x01, // 监控目录；tag 为位域字节（见 my_main.h）
        Post_CMD_Directory     = 0x02, // 动作命令目录帧：[命令字1B][tag 1B][名长][名][参数量][每参:类型+字段名长+字段名][bit7=1时:每参min+max，各按该参类型定宽]，一命令一帧
        Post_Key_Directory     = 0x03, // 按键目录帧 [index 1B][名称长度 1B][名称]，一项一帧
        Monitor_Post           = 0x04, // 监控值帧 Payload: [payloadlen 1B][time 2B]([index 1B][值?B取决于type])×N
        Response               = 0x05, // 通用响应帧 [L][原话cmd][status][附加段][原话payload]
        Pong                   = 0xFF,
    };
    enum Cmd_Get
    {
        Request_Tunable = 0x00, // Payload:[len 1B][index len B]：len=0全量；非0=只补发这些下标（单段最多 REQ_BUF_CAP 个，受池剩余空间约束）
        Request_Monitor = 0x01, // 同上；接收后发送监控目录（推送由订阅位与链路状态决定）
        Request_Command = 0x02, // 同 Request_Tunable 的 [len][index] 格式；分批回传动作命令目录
        Request_KeyDir  = 0x03, // 同 Request_Tunable 的 [len][index] 格式；分批回传按键目录
        Subscribe       = 0x04, // [index 1B][tag 1B]
        Set_Tunable     = 0x05, // 固定9B: [index 1B][value 8B]
        Key_Event       = 0x06, // [index 1B][state 1B]：1=按下 0=抬起，电平幂等
        Ping            = 0xFF,
    };
    // 四张目录表的选择子：序号即 tables 数组下标
    enum Table : uint8_t
    {
        TUN, // 调参表
        MON, // 监控表
        CMD, // 动作命令表
        KEY, // 按键表
    };
    enum RxState
    {
        wait_head, // 等帧头0xA5
        wait_cmd,    // 等待命令字
        wait_len,    // 等长度前缀字节（仅目录请求：Cmd后先收1B index个数，再收这么多个字节）
        wait_data,   // 正在按命令字规定的长度收Payload
        wait_xor,    // 等校验字节，无误后执行命令
    };

    static constexpr uint8_t FRAME_HEAD = 0xA5;      // 固定帧头
    static constexpr uint16_t MAX_PAYLOAD = 445;     // Payload上限445B：整帧最长448B
    static constexpr uint16_t CMD_WAIT_LEN = 0xFFFE; //等待长度的哨兵值

    static constexpr uint8_t REQ_BUF_CAP = 48;  // 四张表共用的增量下标池，只放下标：tables[].tx_ptr 天然切段，48 个正好装满；与 config.req_list_max 同值，足够 4~5 张表
    static constexpr uint16_t MAX_TX = 512;      // 每拍发送额度（字节）：USB 桥保守值，按整帧 len+3 计
    static constexpr uint8_t MON_PACK_MAX = 16; // 监控值帧最多并几项：满额先发一帧（最宽8B值也只有150B，payloadlen 1B 装得下）
    static constexpr uint8_t UNIT_MAX = 8;      // 目录帧单位名截断长度（字节），如 m/s、deg/s
    static constexpr uint8_t DIR_NAME_MAX = 30; // 目录帧名称截断长度（字节）
    // ---- 动作命令表 ----
    static constexpr uint8_t CMD_BASE = 0x80;    // 用户命令段起点，0x80~0x9F共32个合法命令字
    static constexpr uint8_t CMD_NAME_MAX = 32;  // 命令名截断长度（字节）
    static constexpr uint8_t CMD_FIELD_MAX = 24; // 单个字段名截断长度（字节）
    // ---- 按键表 ----
    static constexpr uint8_t KEY_NAME_MAX = 16;  // 按键名截断长度（字节）

    static constexpr uint8_t RESP_ECHO_MAX = 64;  // 原话payload截断处
    static constexpr uint8_t RESP_INFO_MAX = 64;  // 附加段上限（当前基本是只针对ok+info）
    static constexpr uint16_t LINK_TIMEOUT_MS = 300; // 心跳超时：300ms 未收到 Ping 即断链

    RxState rx_state = wait_head;    // 当前处在接收的哪个阶段
    uint8_t rx_cmd = 0;              // 本帧收到的命令字，执行命令时用它判断要做什么
    uint8_t rx_payload[MAX_PAYLOAD]; // 本帧已收到的Payload（目录请求含 [len] 首字节）
    uint16_t rx_len = 0;             // Payload已经收了几个字节（上限445超出uint8，用16位）
    uint16_t rx_expect = 0;          // 本帧Payload总共该收几个字节（由命令字查表得到）
    uint8_t rx_xor = 0;              // 从命令字开始逐字节累计的异或值，最后和收到的校验字节比

    // 四张表的数据源
    const MENU_ITEM *tunable_items;
    MENU_ITEM *monitor_items;
    const CMD_ITEM *cmd_items;
    KEY_ITEM *key_items; // level 会被 Key_Event 差分与看门狗改写 ⇒ 不能是 const
    // 每张目录表一份运行状态，按 Table 序号索引
    struct TableState
    {
        uint8_t req_cmd;     // 本表目录请求/回执命令字
        uint8_t count;       // 表项数
        uint8_t need_tx = 0; // 全量请求还剩几项待发
        uint8_t tx_ptr = 0;  // 增量段末（request_index_buf 下标）
    };
    TableState tables[4];

    uint16_t tx_stamp = 0; // 本拍时间戳
    uint16_t can_use = MAX_TX;// 每拍发送额度
    uint8_t slow_cursor = 0; // 低速批扫描游标（表下标），只在成功发出低速项后推进

    // 增量（补发）池：只放下标，四段天然由 tables[].tx_ptr 切出
    uint8_t request_index_buf[REQ_BUF_CAP] = {};

    // 心跳看门狗
    uint16_t last_ping_ms = 0; // 上次收到 Ping 的时刻（ms 低 16 位）
    bool link_ok = false;      // 链路是否正常

    int usb_fd = -1;// /dev/serial1的POSIX描述符，init里打开，收发共用

    // 发送缓冲
    uint8_t tx_frame[3 + MAX_PAYLOAD];

    // 未知长度返回CMD_WAIT_LEN；0xFFFF表示不认识的命令
    uint16_t cmd_payload_len(uint8_t cmd);

    // 命令字落在0x80~0x9F且外部表里存在同index项时返回表项，否则nullptr
    const CMD_ITEM *find_cmd(uint8_t cmd) const;

    // 把一个参数项的当前值按协议写进out指向的缓冲，返回写了几个字节。
    uint8_t append_value(uint8_t *out, const MENU_ITEM &item);

    // append_value的逆操作：把帧里的value字节按项的真实类型写回data_ptr。
    void write_value(const uint8_t *in, const MENU_ITEM &item);

    // 补帧头、命令、校验后整帧发出
    void send_frame(uint8_t cmd, uint16_t len);

    // 组一帧目录项并发出：kind 取 Table，返回整帧字节数（含 3B 头尾）。
    uint16_t send_one_column(Table kind, uint8_t index);

    // 目录批：按内定优先级逐批发帧，发完一帧才扣预算；额度透支就本拍收工。
    // budget 为 uint16：扣成负数会回绕成 >MAX_TX 的大数，判透支用 >MAX_TX。
    void send_column(uint16_t budget);

    // 直接发一帧通用响应到 tx_frame：raw=原话payload（只做匹配），info=附加信息内容（不含长度前缀）。
    // 0x00 忽略 info；0x80 写 [长度][data]；内定err：bit5=0 忽略 info，bit5=1 长度取 status 低5位
    // （= 长度-1，≤32B），info_len 不参与；串类写裸串并把低 6 位改成串长。
    void send_response(uint8_t cmd, uint8_t status,
                       const uint8_t *raw = nullptr, uint16_t raw_len = 0,
                       const uint8_t *info = nullptr, uint8_t info_len = 0);

    // 校验并登记一次目录请求：len 是下标个数，p 指向 [len] 之后的 index 列表
    uint8_t request_register(uint8_t len, const uint8_t *p, Table t, uint8_t *info);
    void handle_column_request(Table t);// 处理一张表的目录请求
    void handle_command(); // 一帧收齐且校验通过后按命令字直接回响应；目录/监控的批量推送留给tx_tick
    void monitor_tick(bool fast); // true=高速批；false=用剩余额度发低速批

public:
    USB_Comm(const MENU_ITEM *tunable, uint8_t tunable_len,
             MENU_ITEM *monitor, uint8_t monitor_len,
             const CMD_ITEM *cmds, uint8_t cmd_len,
             KEY_ITEM *keys, uint8_t key_len);

    void init(); // 打开/dev/serial1原始FIFO

    // 上位机改过调参的脏标志：Set_Tunable写入成功后由rx置true，本类只置不读不清。
    bool tunable_dirty = false;

    // 心跳掉线回调：超时判定 link_ok 由真变假的当拍同步调用一次
    void (*on_link_lost)() = nullptr;

    // 接收任务：阻塞在read()上等字节，收齐完整帧立即处理并直接回响应
    void rx_task();

    // 发送节拍：每10ms由主循环调用一次。
    void tx_tick();
};

#endif
