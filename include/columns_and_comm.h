#ifndef __COLUMNS_AND_COMM_H__
#define __COLUMNS_AND_COMM_H__

#include "communication.h"

enum VALUE_TYPE_EXPAND : uint8_t
{
    type_spin_state = type_enum_first, // 速度环六态机
};

// 调参表 / 监控表 / 按键表
extern const MENU_ITEM menu_item[];
extern const uint8_t menu_item_count;
extern MENU_ITEM monitor_menu_item[]; // 运行时要改订阅 tag，不能 const
extern const uint8_t monitor_menu_item_count;
extern KEY_ITEM key_table[];

// 动作命令表：每项的 func 绑本文件里的 handler，所以表和处理函数一起放在这里
extern const CMD_ITEM robot_cmds[];

// 目录表清单（顺序任意、缺表不写）+ 上位机通信端点
extern USB_Comm::Column column_table[];
extern USB_Comm comm;

#endif
