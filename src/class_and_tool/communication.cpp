#include "vex.h"
#include "communication.h"
#include <string.h>
#include <fcntl.h>  // open/O_RDWR
#include <unistd.h> // read/write：POSIX层直连raw FIFO，绕开stdio的CRLF加工

// 协议 id → columns 下标
int8_t USB_Comm::find_table(uint8_t id) const
{
    for (uint8_t col = 0; col < column_count; col++)
        if (columns[col].id == id)
            return col;
    return -1;
}

// 再在外部传入的命令表里线性找同index项。表最多32条，每帧只查一次，遍历成本可忽略。
const CMD_ITEM *USB_Comm::find_cmd(uint8_t cmd) const
{
    if (cmd < CMD_BASE)
        return nullptr; // 段外：连命令表都不用查（内建命令字与 0xFF 都走这条）
    int8_t col = find_table(Cmd);
    if (col < 0 || cmd >= CMD_BASE + columns[col].count)
        return nullptr; // 没有命令表，或命令字超出本表登记范围
    return &((CMD_ITEM *)columns[col].src)[cmd - CMD_BASE];
}

// 查下发命令的Payload固定长度。
uint16_t USB_Comm::cmd_payload_len(uint8_t cmd)
{
    switch (cmd)
    {
    case Request_Column: // 目录请求带1B长度前缀（[payloadlen][id][index]xN）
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

USB_Comm::USB_Comm(Column *column, uint8_t count)
    : columns(column), column_count(count)
{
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

// 组一帧目录项并发出。id 是表身份：基础表是 Cmd_Post 的目录帧命令字，枚举码表是它的 type_id（0xA0~0xDF）；
// index 是表内下标（枚举表已在校验时把 value 换成下标）。
uint16_t USB_Comm::send_one_column(uint8_t id, uint8_t index)
{
    int8_t col = find_table(id);
    switch (id)
    {
    case Tun:
    case Mon:
    {
        const MENU_ITEM &item = ((MENU_ITEM *)columns[col].src)[index];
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
        send_frame(id, len);
        return len + 3;
    }
    case Cmd:
    {
        const CMD_ITEM *item = &((CMD_ITEM *)columns[col].src)[index];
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
        send_frame(id, len);
        return len + 3;
    }
    default:
    {
        const char *text;
        uint8_t text_len;
        if (id == Name)
        {
            text = ((KEY_ITEM *)columns[col].src)[index].name;
            text_len = strlen(text);
            if (text_len > KEY_NAME_MAX) text_len = KEY_NAME_MAX;
        }
        else
        {
            text = ((const char *const *)columns[col].src)[index]; // 枚举码表：src 直接是标签表
            text_len = strlen(text);
            if (text_len > DIR_NAME_MAX) text_len = DIR_NAME_MAX;
        }
        tx_frame[2] = id; // 命令字恒为 Name(0x03)，真正的表 id 在 payload[0]
        tx_frame[3] = index;
        tx_frame[4] = text_len;
        memcpy(&tx_frame[5], text, text_len);
        uint16_t len = 3 + text_len;
        send_frame(Name, len);
        return len + 3;
    }
    }
}

void USB_Comm::send_column(uint16_t budget)
{
    if (budget == 0 || budget > MAX_TX)
        return;
    // 全量 burst：按 columns 顺序逐项发，一张发完接着发下一张。
    for (uint8_t col = 0; col < column_count; col++)
    {
        while (columns[col].need_tx > 0)
        {
            uint8_t index = columns[col].count - columns[col].need_tx;
            columns[col].need_tx--;
            budget -= send_one_column(columns[col].id, index);
            if (columns[col].need_tx == 0)
            {
                // 这张表全量发完，回 [payloadlen=1][id]：与"只请求全量"同形，上位机从 echo[1] 认表
                const uint8_t done[2] = {1, columns[col].id};
                send_response(Request_Column, ok, done, 2);
                budget -= 6;
            }
            if (budget == 0 || budget > MAX_TX)
                return;
        }
    }
    // 增量池： 池空回一帧裸 OK
    while (pool_rd != pool_wr)
    {
        PoolItem it = request_pool[pool_rd];
        pool_rd = (pool_rd + 1) % (REQ_BUF_CAP + 1);
        budget -= send_one_column(it.id, it.index);
        if (pool_rd == pool_wr)
        {
            send_response(Request_Column, ok);
            return;
        }
        if (budget == 0 || budget > MAX_TX)
            return;
    }
}

// 校验并登记一次目录请求
uint8_t USB_Comm::request_register(uint8_t id, uint8_t len, const uint8_t *p, uint8_t *info)
{
    int8_t col = find_table(id);
    if (col < 0)
        return index_error;
    for (uint8_t i = 0; i < len; i++)
        if (p[i] >= columns[col].count)
            return index_error;
    if (len == 0)
    {
        // 全量重发：本表增量项作废
        uint8_t out = 0;
        for (uint8_t at = pool_rd; at != pool_wr; at = (at + 1) % (REQ_BUF_CAP + 1))
        {
            PoolItem &src = request_pool[at];
            if (src.id == id)
                continue;
            request_pool[(pool_rd + out) % (REQ_BUF_CAP + 1)] = src;
            out++;
        }
        pool_wr = (pool_rd + out) % (REQ_BUF_CAP + 1); // rd 不动，只把 wr 拉回来
        columns[col].need_tx = columns[col].count;
        return ok;
    }
    // 池满info 回"本次请求受理了几项"
    uint8_t accepted = 0;
    for (uint8_t i = 0; i < len; i++)
    {
        bool dup = false; // 池里已经有这一项（含本轮前面刚入队的）
        for (uint8_t at = pool_rd; at != pool_wr; at = (at + 1) % (REQ_BUF_CAP + 1))
            if (request_pool[at].id == id && request_pool[at].index == p[i])
            {
                dup = true;
                break;
            }
        if (dup)
        {
            accepted++; // 这项最终会被发出去，算受理
            continue;
        }
        if ((pool_wr + 1) % (REQ_BUF_CAP + 1) == pool_rd)
            continue; // 满：写指针再进一格就撞上读指针，后面的项都塞不进去了
        PoolItem &it = request_pool[pool_wr];
        it.id = id;
        it.index = p[i];
        pool_wr = (pool_wr + 1) % (REQ_BUF_CAP + 1);
        accepted++;
    }
    if (accepted == len)
        return ok;
    *info = accepted;
    return retry_info; // 没全收下：回已受理项数，上位机等池空出来再重发剩下的
}

// 只合并上位机的订阅/速率位，保留本机 GETTER 与 KIND（及预留位）
static uint8_t merge_subscribe_tag(uint8_t old_tag, uint8_t incoming)
{
    return (incoming & 0b11000000) | (old_tag & 0b00111111);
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
    case Request_Column: // 清单 / 全量 / 补发都由 payload 里的 id 与 payloadlen 区分；下发留给 tx_tick
    {
        uint8_t payload_len = rx_payload[0];
        if (payload_len == 0)
        {
            // 表清单应答：info 段是 [id][count] 成对排列，一张表 2B，告诉上位机有哪几张表、各多少项，
            // 后面按 id 逐表全量拉，不必硬编码表数。表数由外部数组定，所以直接拼进 tx_frame，
            // 不另开临时数组（临时数组就得写死一个上限，白占栈）
            const uint8_t info_len = 2 * column_count;
            for (uint8_t col = 0; col < column_count; col++)
            {
                tx_frame[6 + 2 * col] = columns[col].id;
                tx_frame[7 + 2 * col] = columns[col].count;
            }
            const uint16_t echo_len = min_u16(rx_len, RESP_ECHO_MAX);
            const uint16_t content = 3 + info_len + echo_len; // 原话cmd + status + [len] + info + 原话payload
            tx_frame[2] = content;
            tx_frame[3] = rx_cmd;
            tx_frame[4] = ok_info;
            tx_frame[5] = info_len;
            if (echo_len > 0)
                memcpy(&tx_frame[6 + info_len], rx_payload, echo_len);
            send_frame(Response, 1 + content); // payload = L字节本身 + content
            break;
        }
        uint8_t id = rx_payload[1];
        uint8_t info = 0; // 登记失败回执的 1B 附加信息，由 request_register 回填
        uint8_t n = payload_len - 1; // 下标个数
        uint8_t status = request_register(id, n, &rx_payload[2], &info);
        if (status != ok)
        {
            // info 长度由 status 的 bit5/低5位决定，这里只给内容指针，长度传 0
            send_response(rx_cmd, status, rx_payload, rx_len, &info, 0);
            break;
        }
        Column &table = columns[find_table(id)];
        if (n == 0)
            send_response(rx_cmd, ok_info, rx_payload, rx_len, &table.count, 1);
        else
            send_response(rx_cmd, ok, rx_payload, rx_len);
        if (n == 0 && table.count == 0)
        {
            // 空表：无 burst 可发，立即补同一帧裸 OK，否则上位机一直等这一批的完成信号。
            // 只认"请求全量 + 表项数为 0"，不要反推 need_tx/池：send_response 里的 write 会让出，
            // 别的表的项可能在这一行之前就被 tx_tick 发完并补过通知，反推会再补一次
            send_response(Request_Column, ok);
        }
        break;
    }
    case Subscribe:
    {
        // Payload: [index][tag]
        // tag 为位域（定义在本文件头部的 communication.h）。上位机主要改 bit7(SUB)/bit6(FAST)；
        // 下位机 merge 时保留 bit5(GETTER) 与 bit2~0(KIND) 及预留位。
        // tag 整字节 0 即退订（bit7=0）。
        int8_t mon = find_table(Mon);
        uint8_t index = rx_payload[0];
        uint8_t tag = rx_payload[1];
        if (index == 0xFF)
        {
            if (mon >= 0)
            {
                MENU_ITEM *items = (MENU_ITEM *)columns[mon].src;
                for (uint8_t i = 0; i < columns[mon].count; i++)
                {
                    uint8_t type = items[i].data_type;
                    if (type != type_str && type != type_other)
                        items[i].tag = merge_subscribe_tag(items[i].tag, tag);
                }
            }
            send_response(Subscribe, ok, rx_payload, rx_len);
        }
        else if (mon >= 0 && index < columns[mon].count)
        {
            MENU_ITEM *items = (MENU_ITEM *)columns[mon].src;
            items[index].tag = merge_subscribe_tag(items[index].tag, tag);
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
        int8_t tun = find_table(Tun);
        uint8_t index = rx_payload[0];
        if (tun < 0 || index >= columns[tun].count)
        {
            send_response(Set_Tunable, index_error, rx_payload, rx_len);
            break;
        }
        write_value(&rx_payload[1], ((MENU_ITEM *)columns[tun].src)[index]);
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
        int8_t key = find_table(Name);
        uint8_t index = rx_payload[0];
        if (key < 0 || index >= columns[key].count)
        {
            send_response(Key_Event, index_error, rx_payload, rx_len);
            break;
        }
        bool down = rx_payload[1] != 0;
        set_key_level(((KEY_ITEM *)columns[key].src)[index], down);
        send_response(Key_Event, ok, rx_payload, rx_len); // 回显原话 payload，重复帧也照回
        break;
    }
    case Ping:
        // 上位机心跳（每80ms）：记下时刻并立刻认可链路，掉线后收到 Ping 可即时恢复推送。
        last_ping_ms = vex::timer::system();
        link_ok = true;
        send_frame(Pong, 0);
        break;

    default:
    {
        // 动作命令。payload 长度已由 cmd_payload_len 按字段表收齐
        const CMD_ITEM *action = find_cmd(rx_cmd);
        if (action != nullptr)
            send_response(rx_cmd, action->func(rx_payload), rx_payload, rx_len);
        break;
    }
    }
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
    int8_t mon = find_table(Mon);
    if (mon < 0)
        return; // 这台车没有监控表
    MENU_ITEM *monitor_items = (MENU_ITEM *)columns[mon].src;
    const uint8_t mon_count = columns[mon].count;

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
        for (uint8_t i = 0; i < mon_count && can_use <= MAX_TX; i++)
            if (monitor_items[i].is_subscribed() && monitor_items[i].is_fast()
                && monitor_items[i].data_type != type_str && monitor_items[i].data_type != type_other)
                post_item(i);
    }
    else
    {
        // 低速批：从游标起扫一圈，最多发一半低速项（防一拍内回绕重复）。
        // 额度只在 send_frame 里按包长事后扣；没发出任何项则游标不动。
        uint8_t slow_total = 0;
        for (uint8_t i = 0; i < mon_count; i++)
            if (monitor_items[i].is_subscribed() && !monitor_items[i].is_fast()
                && monitor_items[i].data_type != type_str && monitor_items[i].data_type != type_other)
                slow_total++;
        uint8_t quota = (slow_total + 1) / 2;
        uint8_t sent = 0, last = slow_cursor;
        for (uint8_t step = 0; step < mon_count && sent < quota && can_use <= MAX_TX; step++)
        {
            uint8_t i = (slow_cursor + step) % mon_count;
            if (!monitor_items[i].is_subscribed() || monitor_items[i].is_fast()
                || monitor_items[i].data_type == type_str || monitor_items[i].data_type == type_other)
                continue;
            post_item(i);
            sent++;
            last = i;
        }
        if (sent > 0)
            slow_cursor = (last + 1) % mon_count;
    }
    if (pack_num > 0)
        flush_pack(); // 发最后不满一帧的尾巴
}

// 10ms发送节拍
void USB_Comm::tx_tick()
{
    tx_stamp = vex::timer::system(); // 本拍时间戳

    monitor_tick(true);// 高速监控
    send_column(can_use);
    monitor_tick(false);// 低速监控
    if (link_ok && (uint16_t)(tx_stamp - last_ping_ms) > LINK_TIMEOUT_MS)
    {// 心跳超时判定
        link_ok = false; // 置假后本条件不再成立，回调天然只触发一次
        // 掉线强制释放：上位机无法再补发抬起。只有 level 真的从 true 变 false 的键才触发回调。
        int8_t key = find_table(Name);
        if (key >= 0)
            for (uint8_t i = 0; i < columns[key].count; i++)
                set_key_level(((KEY_ITEM *)columns[key].src)[i], false);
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
    uint16_t m = 0; // 附加段实际字节数（ok_info 可为 1+255，uint8 装不下）
    if (status == ok_info)
    {
        // 通用 OK+info 容器：自带 1B 长度前缀，data 变长、不限于目录。
        // info 上限天然是 255：长度字段只有 1B，形参也是 uint8_t，不必再夹
        uint8_t d = info_len;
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
