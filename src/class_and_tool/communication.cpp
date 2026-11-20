#include "communication.h"
#include <string.h>
#include <fcntl.h>  // open/O_RDWR
#include <unistd.h> // read/write：POSIX层直连raw FIFO，绕开stdio的CRLF加工

// 查下发命令的Payload固定长度。
// 接收状态机收到命令字后要靠这个数字知道"后面再收几个字节是Payload、
// 再下一个字节就是校验"。不认识的命令返回0xFFFF，调用方据此放弃整帧
// （上限445超出uint8，未知哨兵不能用0xFF）。
uint16_t USB_Comm::cmd_payload_len(uint8_t cmd)
{
    switch (cmd)
    {
    case Request_Tunable: // 目录请求带1B长度前缀（[len][index...]），长度运行时才知
    case Request_Monitor:
    case Request_Command:
    case Request_KeyDir:
        return CMD_WAIT_LEN;
    case Ping:
        return 0;
    case Subscribe:
        return 2; // [index][tag]，tag 为位域；bit7=0 即退订
    case Set_Tunable:
        return 9; // [index][value×8B]，定长，实际宽度由下位机按表里类型取
    case Key_Event:
        return 2; // [index][state]，1=按下 0=抬起
    }

    // 动作命令：payload长度=各字段类型宽度之和（紧凑排列，无填充）
    const CMD_ITEM *item = find_cmd(cmd);
    if (item == nullptr)
        return 0xFFFF; // 既不是内建命令表里也没有：无法定位校验位，整帧放弃
    uint16_t len = 0;
    for (uint8_t i = 0; i < item->field_count; i++)
        len += value_size(item->data_type[i]);
    return len;
}

// 再在外部传入的命令表里线性找同index项。表最多32条，每帧只查一次，遍历成本可忽略。
const CMD_ITEM *USB_Comm::find_cmd(uint8_t cmd) const
{
    if (cmd < CMD_BASE || cmd >= CMD_BASE + tables[CMD].count)
        return nullptr;
    return &cmd_items[cmd - CMD_BASE];
}

// 其余成员都在头文件声明处用类内初始化给了初值，构造函数只接四张表的数据源/项数，
// 并把每张表的目录回执命令字补齐。
USB_Comm::USB_Comm(const MENU_ITEM *tunable, uint8_t tunable_len,
                   MENU_ITEM *monitor, uint8_t monitor_len,
                   const CMD_ITEM *cmds, uint8_t cmd_len,
                   KEY_ITEM *keys, uint8_t key_len)
    : tunable_items(tunable), monitor_items(monitor), cmd_items(cmds), key_items(keys)
{
    tables[TUN].count = tunable_len;
    tables[TUN].req_cmd = Request_Tunable;
    tables[MON].count = monitor_len;
    tables[MON].req_cmd = Request_Monitor;
    tables[CMD].count = cmd_len;
    tables[CMD].req_cmd = Request_Command;
    tables[KEY].count = key_len;
    tables[KEY].req_cmd = Request_KeyDir;
}

void USB_Comm::init()
{
    // 打开User Port原始FIFO：一个描述符同时收发。
    usb_fd = open("/dev/serial1", O_RDWR);
}

// 把参数当前值序列化到发送缓冲。
uint8_t USB_Comm::append_value(uint8_t *out, const MENU_ITEM &item)
{
    if (item.is_getter())
    {
        MenuFloatGetter get = reinterpret_cast<MenuFloatGetter>(item.data_ptr);
        float v = get ? get() : 0.0f;
        memcpy(out, &v, 4);
        return 4;
    }

    switch (item.data_type)
    {
    case type_color:
    {
        uint32_t rgb = *(const uint32_t *)item.data_ptr;
        out[0] = (rgb >> 16) & 0xFF; // R 高字节
        out[1] = (rgb >> 8) & 0xFF;  // G 中字节
        out[2] = rgb & 0xFF;         // B 低字节
        return 3;
    }
    case type_bool:
    case type_on_off:
        // bool显式转成0/1
        out[0] = *(const bool *)item.data_ptr ? 1 : 0;
        return 1;
    default:
    {
        // 直接把变量内存里的字节拷进帧里。依赖通信双方都是小端
        uint8_t n = value_size(item.data_type);
        if (n > 0)
            memcpy(out, item.data_ptr, n);
        return n;
    }
    }
}

// 把帧里的值写回参数变量，append_value的逆过程。
void USB_Comm::write_value(const uint8_t *in, const MENU_ITEM &item)
{
    switch (item.data_type)
    {
    case type_color:
    {
        // 三字节RGB合回菜单使用的0xRRGGBB整数（与append_value拆解顺序严格对应）
        uint32_t rgb = (in[0] << 16) | (in[1] << 8) | in[2];
        *(uint32_t *)item.data_ptr = rgb;
        break;
    }
    case type_bool:
    case type_on_off:
        // 只认0/非0，避免把任意整数值直接写进bool
        *(bool *)item.data_ptr = (in[0] != 0);
        break;
    default:
    {
        // 数值类型：按真实宽度原样拷进变量，高位补的零自然落在被忽略区域
        uint8_t n = value_size(item.data_type);
        if (n > 0)
            memcpy(item.data_ptr, in, n);
        break;
    }
    }
}

// 封帧发出：调用方已把 payload 拼在 tx_frame[2] 起，这里补帧头、命令字和校验，再整帧 write。
void USB_Comm::send_frame(uint8_t cmd, uint16_t len)
{
    tx_frame[0] = FRAME_HEAD;
    tx_frame[1] = cmd;
    uint8_t xor_sum = cmd; // 校验从命令字开始算，帧头A5不参与
    for (uint16_t i = 0; i < len; i++)
        xor_sum ^= tx_frame[2 + i]; // 每来一个数据字节就异或进去
    tx_frame[2 + len] = xor_sum;    // payload后面紧跟校验
    if (usb_fd >= 0)
    {
        write(usb_fd, tx_frame, len + 3); // /dev/serial1原始通道直出，无CRLF翻译
        can_use -= len + 3; // 组好包后按整帧长扣账，不预计算能发多少
    }
}

// 组一帧目录项并发出
uint16_t USB_Comm::send_one_column(Table kind, uint8_t index)
{
    switch (kind)
    {
    case TUN:
    case MON:
    {
        const MENU_ITEM *items;
        uint8_t post_cmd;
        if (kind == TUN)
        {
            items = tunable_items;
            post_cmd = Post_Tunable_Directory;
        }
        else
        {
            items = monitor_items;
            post_cmd = Post_Monitor_Directory;
        }
        const MENU_ITEM &item = items[index];
        uint8_t vlen = value_size(item.data_type); // str/other 为 0
        uint8_t name_len = strlen(item.Chinese_name);
        if (name_len > DIR_NAME_MAX) name_len = DIR_NAME_MAX;
        uint8_t unit_len = item.unit != nullptr ? strlen(item.unit) : 0;
        if (unit_len > UNIT_MAX) unit_len = UNIT_MAX;
        tx_frame[2] = index;
        tx_frame[3] = item.data_type;
        tx_frame[4] = item.tag;
        tx_frame[5] = name_len;
        memcpy(&tx_frame[6], item.Chinese_name, name_len);
        tx_frame[6 + name_len] = unit_len;
        if (unit_len > 0)
            memcpy(&tx_frame[7 + name_len], item.unit, unit_len);
        append_value(&tx_frame[7 + name_len + unit_len], item);
        uint16_t len = 5 + name_len + unit_len + vlen;
        send_frame(post_cmd, len);
        return len + 3;
    }
    case CMD:
    {
        const CMD_ITEM *item = &cmd_items[index];
        uint16_t pos = 4; // 前 2B 留给内容长度，内容从 tx_frame[4] 起
        tx_frame[pos] = CMD_BASE + index;
        pos++;
        tx_frame[pos] = item->ranges != nullptr ? (CMD_ITEM::if_range | item->tag) : item->tag;
        pos++;
        uint8_t name_len = strlen(item->name);
        if (name_len > CMD_NAME_MAX) name_len = CMD_NAME_MAX;
        tx_frame[pos] = name_len;
        pos++;
        memcpy(&tx_frame[pos], item->name, name_len);
        pos += name_len;
        tx_frame[pos] = item->field_count;
        pos++;
        for (uint8_t f = 0; f < item->field_count; f++)
        {
            tx_frame[pos] = item->data_type[f];
            pos++;
            uint8_t flen = strlen(item->field_name[f]);
            if (flen > CMD_FIELD_MAX) flen = CMD_FIELD_MAX;
            tx_frame[pos] = flen;
            pos++;
            memcpy(&tx_frame[pos], item->field_name[f], flen);
            pos += flen;
        }
        if (item->ranges != nullptr)
        {
            const uint8_t *raw = reinterpret_cast<const uint8_t *>(item->ranges);
            uint16_t src = 0;
            for (uint8_t f = 0; f < item->field_count; f++)
            {
                const uint8_t sz = value_size(item->data_type[f]);
                memcpy(&tx_frame[pos], &raw[src], sz); // min
                pos += sz; src += sz;
                memcpy(&tx_frame[pos], &raw[src], sz); // max
                pos += sz; src += sz;
            }
        }
        const uint16_t content = pos - 4;
        tx_frame[2] = content & 0xFFu;
        tx_frame[3] = content >> 8;
        uint16_t len = pos - 2;
        send_frame(Post_CMD_Directory, len);
        return len + 3;
    }
    case KEY:
    {
        const KEY_ITEM &item = key_items[index];
        uint8_t name_len = strlen(item.name);
        if (name_len > KEY_NAME_MAX) name_len = KEY_NAME_MAX;
        tx_frame[2] = index;
        tx_frame[3] = name_len;
        memcpy(&tx_frame[4], item.name, name_len);
        uint16_t len = 2 + name_len;
        send_frame(Post_Key_Directory, len);
        return len + 3;
    }
    }
    return 0;
}

void USB_Comm::send_column(uint16_t budget)
{
    if (budget == 0 || budget > MAX_TX)
        return;
    // 全量 burst：按 TUN → MON → CMD → KEY 优先级，一拍拍一张表，发完补"传完通知"
    for (uint8_t k = 0; k < 4; k++)
    {
        if (tables[k].need_tx == 0)
            continue;
        while (1)
        {
            uint8_t index = tables[k].count - tables[k].need_tx;
            budget -= send_one_column((Table)k, index);
            tables[k].need_tx--;
            if (tables[k].need_tx == 0)
            {
                send_response(tables[k].req_cmd, ok);
                budget -= 6;
                return;
            }
            if (budget == 0 || budget > MAX_TX)
                return;
        }
    }
    // 增量池：最大 ptr = 栈顶段末，次大 = 该段起点；一次扫描同时取前两名
    Table top = TUN;
    uint8_t max_ptr = 0, mid_ptr = 0;
    for (uint8_t k = 0; k < 4; k++)
    {
        if (tables[k].tx_ptr > max_ptr)
        {
            mid_ptr = max_ptr; // 原最大降为次大
            max_ptr = tables[k].tx_ptr;
            top = (Table)k;
        }
        else if (tables[k].tx_ptr > mid_ptr)
            mid_ptr = tables[k].tx_ptr;
    }
    if (max_ptr == 0)
        return;
    while (1)
    {
        budget -= send_one_column(top, request_index_buf[tables[top].tx_ptr - 1]); // 段尾 LIFO
        tables[top].tx_ptr--;
        if (tables[top].tx_ptr == mid_ptr)
        {
            send_response(tables[top].req_cmd, ok);
            budget -= 6;
            tables[top].tx_ptr = 0;
            return;
        }
        if (budget == 0 || budget > MAX_TX)
            return;
    }
}

// 校验并登记一次目录请求。全量绝对优先：到达时作废本表增量段；增量先校验长度/下标，
// 再查在途与池空间。返回 RespStatus；info 回填附加信息
// （长度超限=REQ_BUF_CAP，池满=池空余；在途回 busy、成功与下标越界不写）。
// 池里只存下标；四段天然由 tables[].tx_ptr 切出 [0:A)[A:B)[B:C)[C:D)。
uint8_t USB_Comm::request_register(uint8_t len, const uint8_t *p, Table t, uint8_t *info)
{
    if (len > REQ_BUF_CAP)
    {
        *info = REQ_BUF_CAP;
        return reject_info;
    }
    for (uint8_t i = 0; i < len; i++)
        if (p[i] >= tables[t].count)
            return index_error;
    if (len == 0)
    {// 全量重发整表（段起点靠"比自己小的
        if (tables[t].tx_ptr != 0)
        {// 先作废本表增量段：池必须保持紧密排布
            uint8_t fill = 0;
            for (uint8_t k = 0; k < 4; k++)
                if (tables[k].tx_ptr > fill)
                    fill = tables[k].tx_ptr;
            uint8_t start = 0;
            for (uint8_t k = 0; k < 4; k++)
                if (k != t && tables[k].tx_ptr < tables[t].tx_ptr && tables[k].tx_ptr > start)
                    start = tables[k].tx_ptr;
            uint8_t bytes = tables[t].tx_ptr - start;
            if (fill > tables[t].tx_ptr)
                memmove(&request_index_buf[start], &request_index_buf[tables[t].tx_ptr], fill - tables[t].tx_ptr);
            for (uint8_t k = 0; k < 4; k++)
                if (k != t && tables[k].tx_ptr > tables[t].tx_ptr)
                    tables[k].tx_ptr -= bytes;
            tables[t].tx_ptr = 0;
        }
        tables[t].need_tx = tables[t].count;
        return ok;
    }
    uint8_t fill = 0; // 池已占用 = 最大段末
    for (uint8_t k = 0; k < 4; k++)
        if (tables[k].tx_ptr > fill)
            fill = tables[k].tx_ptr;
    if (tables[t].need_tx != 0 || tables[t].tx_ptr != 0)
        return busy; // 全量/本表增量在途：设备忙，重发无意义
    if (fill + len > REQ_BUF_CAP)
    {
        *info = REQ_BUF_CAP - fill;
        return retry_info; // 池暂时放不下：回池空余，上位机等池空出来再重发
    }
    memcpy(&request_index_buf[fill], p, len);
    tables[t].tx_ptr = fill + len;
    return ok;
}

// 只合并上位机的订阅/速率位，保留本机 GETTER 与 KIND（及预留位）
static uint8_t merge_subscribe_tag(uint8_t old_tag, uint8_t incoming)
{
    return (incoming & 0b11000000) | (old_tag & 0b00111111);
}

// 处理一张表的目录请求：登记（全量/增量）+ 立即回执；批量下发由 send_column 在 tx_tick 里做。
// rx_payload = [len][index...]，len 是下标个数，0 表示全量；整段原样回显，超长由 send_response 截到 64B。
void USB_Comm::handle_column_request(Table t)
{
    uint8_t info = 0; // 登记失败回执的 1B 附加信息，由 request_register 回填
    uint8_t count = rx_payload[0];
    uint8_t status = request_register(count, &rx_payload[1], t, &info);
    if (status != ok)
    {
        // info 长度由 status 的 bit5/低5位决定，这里只给内容指针，长度传 0
        send_response(rx_cmd, status, rx_payload, rx_len, &info, 0);
        return;
    }
    if (count == 0)
        send_response(rx_cmd, ok_info, rx_payload, rx_len, &tables[t].count, 1);
    else
        send_response(rx_cmd, ok, rx_payload, rx_len);
    if (tables[t].need_tx == 0 && tables[t].tx_ptr == 0)
        send_response(rx_cmd, ok); // 空表：无burst可发，立即确认
}

// 电平边沿 → 回调：只有 level 真正改变才触发
static void set_key_level(KEY_ITEM &item, bool new_level)
{
    if (item.level == new_level)
        return;
    item.level = new_level;
    if (new_level)
        item.on_press();
    else
        item.on_release();
}

// 处理上位机下发的命令
void USB_Comm::handle_command()
{
    switch (rx_cmd)
    {
    case Request_Tunable:
        handle_column_request(TUN);
        break;
    case Request_Monitor:
        handle_column_request(MON);
        break;
    case Request_Command:
        handle_column_request(CMD);
        break;
    case Request_KeyDir:
        handle_column_request(KEY);
        break;
    case Subscribe:
    {
        // Payload: [index][tag]
        // tag 为位域（见 my_main.h）。上位机主要改 bit7(SUB)/bit6(FAST)；
        // 下位机 merge 时保留 bit5(GETTER) 与 bit2~0(KIND) 及预留位。
        // tag 整字节 0 即退订（bit7=0）。
        uint8_t index = rx_payload[0];
        uint8_t tag = rx_payload[1];
        if (index == 0xFF)
        {
            for (uint8_t i = 0; i < tables[MON].count; i++)
            {
                VALUE_TYPE t = monitor_items[i].data_type;
                if (t != type_str && t != type_other)
                    monitor_items[i].tag = merge_subscribe_tag(monitor_items[i].tag, tag);
            }
            send_response(Subscribe, ok, rx_payload, rx_len);
        }
        else if (index < tables[MON].count)
        {
            monitor_items[index].tag = merge_subscribe_tag(monitor_items[index].tag, tag);
            send_response(Subscribe, ok, rx_payload, rx_len);
        }
        else
            // 下标超表：原来是静默丢弃，上位机以为订上了却永远收不到值。
            // 明确拒绝+内定err，重发无意义（该做的是刷目录）
            send_response(Subscribe, index_error, rx_payload, rx_len);
        break;
    }
    case Set_Tunable:
    {
        // Payload: [index][value×8B]。写参发生在机器人静止时，rx线程直接写即可。
        uint8_t index = rx_payload[0];
        if (index >= tables[TUN].count)
        {
            send_response(Set_Tunable, index_error, rx_payload, rx_len);
            break;
        }
        write_value(&rx_payload[1], tunable_items[index]);
        tunable_dirty = true;
        // 成功/失败统一走 Response：原话 payload 回显即 ACK 结算依据；
        // 生效值由上位机按自己设置的值或重拉目录得到，不再另发 Tunable_Echo。
        send_response(rx_cmd, ok, rx_payload, rx_len);
        break;
    }
    case Key_Event:
    {
        // 按键事件：[index][state]，1=按下 / 0=抬起。按边沿处理：level 不变就忽略，
        // 只有电平跳变才调 on_press/on_release；同电平重复帧是幂等的，无副作用。
        uint8_t index = rx_payload[0];
        if (index >= tables[KEY].count)
        {
            send_response(Key_Event, index_error, rx_payload, rx_len);
            break;
        }
        bool down = rx_payload[1] != 0;
        set_key_level(key_items[index], down);
        send_response(Key_Event, ok, rx_payload, rx_len); // 回显原话 payload，重复帧也照回
        break;
    }
    case Ping:
        // 上位机心跳（每80ms）：记下时刻并立刻认可链路，掉线后收到 Ping 可即时恢复推送。
        last_ping_ms = get_time_ms();
        link_ok = true;
        send_frame(Pong, 0);
        break;

        // 内建命令未实现的分支；动作命令不靠switch，在下面统一分发
    }

    // 动作命令分发：内建switch处理完后，凡是命令表里有的命令字都在这里直接执行。
    // payload长度已由cmd_payload_len按表收齐，handler按自己的字段表解读即可。
    // handler 返回 Response status（ok/busy/reject…），原样回给上位机。
    const CMD_ITEM *action = find_cmd(rx_cmd);
    if (action != nullptr)
        send_response(rx_cmd, action->func(rx_payload), rx_payload, rx_len);
}

// 分区推送，每次tx_tick调用一次：
//   位域：无 SUB 不发；FAST 每拍全发；仅 SUB 则从游标起每拍发一半，轮转覆盖全表。
// 本函数只按当前tick的值发，不推进tick——推进由tx_tick末尾统一做。
void USB_Comm::monitor_tick(bool fast)
{
    // 掉线（300ms没见Ping）时只停监控值推送，订阅档位和表里数据都保留，Ping恢复即续传。
    // 不设「上位机要过目录」的门：目录没到时上位机按 index 查不到项就丢剩余，值帧可丢、下拍即补。
    if (!link_ok || can_use > MAX_TX)
        return;

    // 本批的项打包成若干帧：满 MON_PACK_MAX 项就先发一帧，tx_frame 原地复用接着攒。
    // 一帧= [A5][CMD][payloadlen][time 2B]([index][值])×N [XOR]，不带类型与项数——
    // 上位机按目录里登记的index→类型推进偏移，走到payload末尾即止。
    uint8_t pack_num = 0;
    uint16_t pos = 5; // tx_frame[2]=payloadlen(回填) [3][4]=time，项从[5]起

    tx_frame[3] = tx_stamp & 0xFF;
    tx_frame[4] = (tx_stamp >> 8) & 0xFF;

    auto flush_pack = [&]()
        {
            tx_frame[2] = pos - 3; // payloadlen：time+全部项
            send_frame(Monitor_Post, pos - 2);
            pack_num = 0;
            pos = 5;
        };

    auto post_item = [&](uint8_t index)
        {
            if (pack_num >= MON_PACK_MAX)
                flush_pack(); // 攒满一帧先发，后面的项进下一帧
            tx_frame[pos] = index;
            pos++;
            uint8_t vlen = append_value(&tx_frame[pos], monitor_items[index]);
            pos += vlen;
            pack_num++;
        };

    if (fast)
    {
        // 高速批每拍全发，独占包：不与低速项并包，额度不足时才能只砍低速。
        // str/other 无定长值，混进来会让 index 后面缺值、整包错位，与低速批一致地过滤掉
        for (uint8_t i = 0; i < tables[MON].count && can_use <= MAX_TX; i++)
            if (monitor_items[i].is_subscribed() && monitor_items[i].is_fast()
                && monitor_items[i].data_type != type_str && monitor_items[i].data_type != type_other)
                post_item(i);
    }
    else
    {
        // 低速批：从游标起扫一圈，最多发一半低速项（防一拍内回绕重复）。
        // 额度只在 send_frame 里按包长事后扣；没发出任何项则游标不动。
        uint8_t slow_total = 0;
        for (uint8_t i = 0; i < tables[MON].count; i++)
            if (monitor_items[i].is_subscribed() && !monitor_items[i].is_fast()
                && monitor_items[i].data_type != type_str && monitor_items[i].data_type != type_other)
                slow_total++;
        uint8_t quota = (slow_total + 1) / 2;
        uint8_t sent = 0, last = slow_cursor;
        for (uint8_t k = 0; k < tables[MON].count && sent < quota && can_use <= MAX_TX; k++)
        {
            uint8_t i = (slow_cursor + k) % tables[MON].count;
            if (!monitor_items[i].is_subscribed() || monitor_items[i].is_fast()
                || monitor_items[i].data_type == type_str || monitor_items[i].data_type == type_other)
                continue;
            post_item(i);
            sent++;
            last = i;
        }
        if (sent > 0)
            slow_cursor = (last + 1) % tables[MON].count;
    }
    if (pack_num > 0)
        flush_pack(); // 发最后不满一帧的尾巴
}

// 10ms发送节拍
void USB_Comm::tx_tick()
{
    tx_stamp = get_time_ms(); // 本拍时间戳，同拍发出的监控帧共用同一个

    monitor_tick(true);// 高速监控
    send_column(can_use);
    monitor_tick(false);// 低速监控
    if (link_ok && (uint16_t)(tx_stamp - last_ping_ms) > LINK_TIMEOUT_MS)
    {// 心跳超时判定
        link_ok = false; // 置假后本条件不再成立，回调天然只触发一次
        // 掉线强制释放：上位机无法再补发抬起。只有 level 真的从 true 变 false 的键才触发回调。
        for (uint8_t i = 0; i < tables[KEY].count; i++)
            set_key_level(key_items[i], false);
        if (on_link_lost != nullptr)
            on_link_lost(); // 断线回调
    }
    can_use = MAX_TX; // 拍末重置
}

// 直接发一帧通用响应
void USB_Comm::send_response(uint8_t cmd, uint8_t status,
                             const uint8_t *raw, uint16_t raw_len,
                             const uint8_t *info, uint8_t info_len)
{
    uint8_t m = 0; // 附加段实际字节数
    if (status == ok_info)
    {
        // 通用 OK+info 容器：自带 1B 长度前缀，data 变长、不限于目录
        uint8_t d = min_u8(info_len, RESP_INFO_MAX - 1);
        tx_frame[5] = d;
        for (uint8_t i = 0; i < d; i++)
            tx_frame[6 + i] = info[i];
        m = 1 + d;
    }
    else if (status != ok)
    {
        if (get_bit(status, 6))
        {
            // 内定err：长度以 status 低5位为准（= 长度-1，最多 32B）；bit5=0 表示无 info，
            // 调用方传的 info/info_len 一律忽略。
            uint8_t d = get_bit(status, 5) ? get_low(status, 5) + 1 : 0;
            for (uint8_t i = 0; i < d; i++)
                tx_frame[5 + i] = info[i];
            m = d;
        }
        else
        {
            // 串类：低 6 位就是串长，裸串（0x01~0x3F / 0x81~0xBF 各值都有实义）
            uint8_t d = min_u8(info_len, 0b00111111);
            status = (status & 0b11000000) | d;
            for (uint8_t i = 0; i < d; i++)
                tx_frame[5 + i] = info[i];
            m = d;
        }
    }
    uint16_t len = min_u16(raw_len, RESP_ECHO_MAX);
    uint16_t content = 2 + m + len; // 原话cmd + status + 附加段 + 原话payload
    tx_frame[2] = content;             // L：本字节之后到校验前的总字节数
    tx_frame[3] = cmd;
    tx_frame[4] = status;
    if (len > 0)
        memcpy(&tx_frame[5 + m], raw, len);
    send_frame(Response, 1 + content); // payload = L字节本身 + content
}

// 接收入口：独立任务 收齐完整帧立即处理并直接回响应
void USB_Comm::rx_task()
{
    uint8_t ch;
    while (true)
    {
        if (usb_fd < 0)
        {
            vex::wait(10, vex::msec); // 通道没打开，空等
            continue;
        }
        if (read(usb_fd, &ch, 1) != 1)
        {
            vex::wait(5, vex::msec); // 读失败：避免错误状态下忙等
            continue;
        }
        switch (rx_state)
        {
        case wait_head:
            if (ch == FRAME_HEAD)
                rx_state = wait_cmd;
            break;

        case wait_cmd:
        {
            // 帧头后的第一个字节是命令字，先查它该带几字节Payload
            uint16_t expect = cmd_payload_len(ch);
            if (expect == 0xFFFF)
            {
                // 未知命令返回error
                send_response(ch, cmd_unknown);
                rx_state = wait_head;
                break;
            }
            rx_cmd = ch;
            rx_expect = expect;
            rx_len = 0;
            rx_xor = ch; // 校验从命令字起算，不含帧头
            // 长度前缀模式（目录请求）先多等一个字节拿长度；定长/零长命令直接走
            if (expect == CMD_WAIT_LEN)
                rx_state = wait_len;
            else
                rx_state = (expect > 0) ? wait_data : wait_xor;
            break;
        }

        case wait_len:
            // [len] 本身就是 Payload 的第 1 字节（目录请求 payload = [len][index...]），
            // 存进 rx_payload 才能把整段原话原样回显，不必现场重建。
            rx_payload[0] = ch;
            rx_expect = (uint16_t)(1 + ch); // 含长度前缀的 Payload 总长
            rx_xor ^= ch;
            rx_len = 1;
            rx_state = (rx_expect > rx_len) ? wait_data : wait_xor; // len=0 全量：下一字节就是校验
            break;

        case wait_data:
            // 收数据的同时一边存一边累计校验。
            if (rx_len < MAX_PAYLOAD)
                rx_payload[rx_len] = ch;
            rx_len++;
            rx_xor ^= ch;
            if (rx_len >= rx_expect)
                rx_state = wait_xor; // 数据收够了，下一个字节必须是校验
            break;

        case wait_xor:
            rx_state = wait_head;
            // 校验原理：rx_xor是Cmd和全部Payload的异或，再异或收到的校验字节，
            if ((rx_xor ^ ch) == 0 && rx_len <= MAX_PAYLOAD)
                handle_command();
            else
                // 校验失败
                send_response(rx_cmd, xor_error, rx_payload, rx_len);
            break;
        }
    }
}
