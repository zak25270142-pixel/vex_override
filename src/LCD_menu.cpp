#include "my_main.h"
#include "menu_func.h"
#include "key_set.h"
#include "LCD_menu.h"
#include "ai_vision.h"
#include "robot_and_control.h"
#include "columns_and_comm.h"

enum MENU_state : uint8_t
{
    pre = 0,
    main,
    ai_vision,
};

static MENU_state menu_state = pre;

MENU menu(menu_item,
          menu_item_count,
          menu_key_reset,
          menu_tc_key_reset,
          monitor_menu_item,
          monitor_menu_item_count);

// 颜色名称、显示颜色与检测结果逐项对应
static const AI_VISION_MENU_OBJECT ai_vision_objects[] = {
    {"RED", 0xFF0000, &ai_colors[0].visible, &ai_colors[0].center_x,
     &ai_colors[0].center_y, &ai_colors[0].width, &ai_colors[0].height},
    {"YELLOW", 0xFFFF00, &ai_colors[1].visible, &ai_colors[1].center_x,
     &ai_colors[1].center_y, &ai_colors[1].width, &ai_colors[1].height},
    {"BLUE", 0x0000FF, &ai_colors[2].visible, &ai_colors[2].center_x,
     &ai_colors[2].center_y, &ai_colors[2].width, &ai_colors[2].height},
    {"GRAY", 0xAAAAAA, &ai_colors[3].visible, &ai_colors[3].center_x,
     &ai_colors[3].center_y, &ai_colors[3].width, &ai_colors[3].height},
    {"TAG", 0xFFFFFF, &ai_tag.visible, &ai_tag.center_x,
     &ai_tag.center_y, &ai_tag.width, &ai_tag.height},
};

static const uint8_t AI_VISION_TAG_INDEX = 4;

static bool ai_vision_connected()
{
    return ai_sensor.installed();
}

static AI_VISION_MENU ai_vision_menu(
    ai_vision_connected,
    ai_vision_objects,
    sizeof(ai_vision_objects) / sizeof(ai_vision_objects[0]),
    AI_VISION_TAG_INDEX,
    &ai_tag.id,
    &ai_tag.angle_deg,
    ai_object_count,
    ai_vision_menu_key,
    menu.table_color,
    menu.bg_color);

static bool remote_drive = true;
// button3 标签与颜色同步到 joystick_drive_on：开=遥控器控车(绿)，关=摇杆控菜单并交出底盘(灰)
static void refresh_remote_button()
{
    if (remote_drive)
    {
        button3.reset_button_name("remote:on", 14, 16);
        button3.reset_button_color(vex::color(0x00cc44), vex::color(0x005511));
    }
    else
    {
        button3.reset_button_name("remote:off", 14, 16);
        button3.reset_button_color(vex::color(0x777777), vex::color(0x222222));
    }
    button3.draw_button(Screen_Button::draw_released);
}

void refresh_menu()
{
    switch (menu_state)
    {
    case pre:
        if (key_enter.read())
        {
            menu_state = main;
            menu_key_reset();
            menu.refresh();
        }
        else if (key_shift.read())
        {
            menu_state = ai_vision;
            ai_vision_menu.init();
        }
        else if (key_remote.read())
        {
            // 遥控器控车开关：开=摇杆只当数据源开车；关=摇杆操作菜单并交出底盘（互锁见 docs/代码补充注释/05）
            remote_drive = !remote_drive;
            if (remote_drive)
            {
                left_axis.state = Remote_Control::only_value;
                right_axis.state = Remote_Control::only_value;
                robot_action.manual();
            }
            else
            {
                left_axis.state = Remote_Control::middle;
                right_axis.state = Remote_Control::middle;
                robot_action.stop_move(); // 解除手柄任务指针交出底盘
            }
            refresh_remote_button();
        }
        break;

    case main:
        if (key_up.read())
            menu.up();
        else if (key_down.read())
            menu.down();
        else if (key_enter.read())
            menu.enter();
        else if (key_back.read())
        {
            if (menu.inner_menu)
                menu.back();
            else
                pre_menu_init();
        }
        else if (key_shift.read())
            menu.shift();
        else if (key_add.read())
            menu.add();
        else if (key_reduce.read())
            menu.reduce();
        else if (menu.is_monitor_menu)
            menu.refresh_value();

        // 上位机改过调参的脏标志：自取自清，调参界面补刷一帧
        if (comm.tunable_dirty)
        {
            comm.tunable_dirty = false;
            if (!menu.is_monitor_menu)
                menu.refresh_value();
        }
        break;

    case ai_vision:
        if (key_back.read())
            pre_menu_init();
        else
            ai_vision_menu.refresh();
        break;
    }
}

void pre_menu_init()
{
    reset_origin();
    Brain.Screen.drawRectangle(0, 0, 480, 272, vex::black);
    pre_menu_key();
    refresh_remote_button(); // 进/回待机屏时把标签同步到当前开关状态
    menu_state = pre;
}
