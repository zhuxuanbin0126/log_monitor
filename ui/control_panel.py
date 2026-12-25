from PySide6.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QGridLayout, QLabel, QComboBox,
    QPushButton, QGroupBox, QSpinBox, QCheckBox, QFileDialog, QLineEdit,
    QSizePolicy,
)
from PySide6.QtCore import Qt, Signal
from config import default_dev_type, supported_dev_types
from service.device_utils import is_android_device

SCREENSHOT_SUPPORTED_DEV_TYPES = frozenset({
    "H6", "H8", "H4K", "B6L", "B8L", "B8H", "A3L", "A4L", "A5L", "A6L",
    "C16H", "H16", "H20",
})
"""支持截图的机型前缀（口径同 ScreenshotService.capture_screenshot）。"""


def is_screenshot_supported(device_id):
    """该设备是否支持截图（机型在支持列表内且为 Android）。"""
    dev_type_prefix = device_id.split('-')[0] if '-' in device_id else device_id
    return (dev_type_prefix in SCREENSHOT_SUPPORTED_DEV_TYPES
            and is_android_device(device_id))

# 能力标识：统一「设备能力 → 控件」映射（主窗口按选中设备刷新，面板合并
# 监控/任务状态后应用到按钮，并把禁用原因写入 tooltip 与状态栏）
CAP_COMMON = "common"
"""不随机型差异禁用、仅在监控/任务进行中禁用的常规操作。"""
CAP_START_COUNT = "start_count"
CAP_SCREENSHOT = "screenshot"
CAP_PROTOCOL_PROGRAM = "protocol_program"
CAP_SEND_PROGRAM = "send_program"
CAP_EXPORT_PROGRAM = "export_program"
CAP_COUNT_INIT = "count_init"
CAP_ADB_CONTROLS = "adb_controls"
CAP_SSH_CONTROLS = "ssh_controls"
CAP_CLEAR_HISTORY = "clear_history"

_CAPABILITY_LABELS = {
    CAP_START_COUNT: "播放器启动次数",
    CAP_SCREENSHOT: "截图",
    CAP_PROTOCOL_PROGRAM: "协议发送节目",
    CAP_SEND_PROGRAM: "发送节目",
    CAP_EXPORT_PROGRAM: "导出节目",
    CAP_COUNT_INIT: "开关机初始化",
    CAP_ADB_CONTROLS: "ADB开关",
    CAP_SSH_CONTROLS: "SSH开关",
    CAP_CLEAR_HISTORY: "清理历史数据",
}
_CAPABILITY_STATUS_ORDER = (
    CAP_START_COUNT, CAP_SCREENSHOT, CAP_PROTOCOL_PROGRAM, CAP_SEND_PROGRAM,
    CAP_EXPORT_PROGRAM, CAP_COUNT_INIT, CAP_ADB_CONTROLS, CAP_SSH_CONTROLS,
    CAP_CLEAR_HISTORY,
)


class ControlPanel(QWidget):
    """控制面板类，负责顶部控制面板的功能"""
    # 定义信号
    refresh_clicked = Signal()
    dev_type_changed = Signal(str)
    enable_adb_clicked = Signal()
    disable_adb_clicked = Signal()
    enable_ssh_clicked = Signal()
    disable_ssh_clicked = Signal()
    clear_history_clicked = Signal()
    stop_task_clicked = Signal()
    resume_task_clicked = Signal()
    start_monitor_clicked = Signal(int, bool, bool, bool, bool, str)
    stop_monitor_clicked = Signal()
    query_selected_clicked = Signal(str)
    export_query_results_clicked = Signal()
    """导出最近一次「查询全部信息」的结果（默认 output/excel）。"""
    export_program_clicked = Signal()
    """节目导出（发送节目的逆向：设备端打包 → 拉回本地并解析）。"""
    preview_screenshot_clicked = Signal()
    """截图预览（单台：读存档，无存档则协议抓一张）。"""
    protocol_program_clicked = Signal()
    """协议发送节目（Android PlayTask / Linux SDK1，按设备类型自动适配）。"""
    comm_manage_clicked = Signal()
    """打开「通信管理」弹窗（手动找卡、9527/10001 监听开关、心跳周期）。"""
    status_message = Signal(str)
    """能力禁用原因汇总（主窗口写入状态栏，任务进行中不覆盖任务状态）。"""
    
    def __init__(self, parent=None):
        super().__init__(parent)
        self.dev_type = default_dev_type
        self._monitoring = False
        self._task_running = False
        self._scanning = False
        self._resume_available = False
        self._resume_count = 0
        self._protocol_send_eligible = False
        self._adb_controls_eligible = False
        self._ssh_controls_eligible = False
        self._capabilities = {}
        self._capability_widgets = {}
        self._base_tooltips = {}
        self.init_ui()
        
    def init_ui(self):
        """初始化UI"""
        control_layout = QVBoxLayout(self)
        # 纵向高度锁定为内容高度（Maximum）：主窗口放大时多余空间全部留给设备列表，
        # 不再把控制面板撑高产生大片空白；横向仍可随窗口伸展。
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Maximum)

        # 第一行：设备类型选择、刷新按钮、通信管理与刷新状态显示
        self.create_top_row(control_layout)
        
        # 第二行：监控控制
        self.create_monitor_control(control_layout)
        
        # 查询/控制按钮按功能分组排布（不再横向堆叠）
        self.create_action_groups(control_layout)
        
        control_layout.setContentsMargins(5, 5, 5, 5)
        self.setStyleSheet(
            'QPushButton[danger="true"] { color: #b03a2e; border: 1px solid #d98880; }'
            'QPushButton[danger="true"]:disabled { color: #c9b7b4; border: 1px solid #e6d7d5; }'
        )
        self._setup_capabilities()
        
    def create_top_row(self, parent_layout):
        """创建顶部行布局"""
        top_row_layout = QHBoxLayout()
        
        self.dev_type_label = QLabel("设备类型:")
        self.dev_type_combo = QComboBox()
        self.dev_type_combo.setEditable(True)  # 设置为可编辑，允许手动输入
        self.dev_type_combo.setMinimumWidth(150)  # 增加下拉框宽度
        for dev_type in supported_dev_types:
            self.dev_type_combo.addItem(dev_type)
        self.dev_type_combo.setCurrentText(self.dev_type)
        self.dev_type_combo.currentTextChanged.connect(self.on_dev_type_changed)
        
        self.refresh_button = QPushButton("刷新设备列表")
        self.refresh_button.clicked.connect(self.refresh_clicked.emit)

        # 通信管理：手动找卡、监听 9527/10001 开关、心跳周期统一收进弹窗
        self.comm_button = QPushButton("通信管理")
        self.comm_button.setToolTip(
            "通信管理：手动找卡（IP/区间/CIDR）、监听 9527（Linux）/10001（Android）开关、\n"
            "心跳包周期设置；保存后立即生效并持久化")
        self.comm_button.clicked.connect(self.comm_manage_clicked.emit)

        # 添加刷新状态显示标签（刷新后显示当前设备数）
        self.refresh_status_label = QLabel("就绪")
        self.refresh_status_label.setStyleSheet("color: green;")
        self.refresh_status_label.setMinimumWidth(160)

        # 任务控制按钮：并入顶部工具条，控制面板更矮、设备列表区域更高
        self.stop_task_button = QPushButton("中断任务")
        self.stop_task_button.setEnabled(False)
        self.stop_task_button.setToolTip("停止派发新设备，已在执行的当台会正常收尾（不强杀线程）")
        self.stop_task_button.clicked.connect(self.stop_task_clicked.emit)

        self.resume_task_button = QPushButton("继续执行上一个任务")
        self.resume_task_button.setEnabled(False)
        self.resume_task_button.setToolTip("对上次被中断/未完成的任务，从断点继续执行剩下的设备")
        self.resume_task_button.clicked.connect(self.resume_task_clicked.emit)

        # 清理历史数据（控制类操作：选择范围 → 预览 → 后台执行）
        self.clear_history_button = self._danger_button(
            "清理历史数据",
            "清理本机历史数据：选择范围 → 预览路径与文件 → 后台删除（不可恢复）")
        self.clear_history_button.clicked.connect(self.clear_history_clicked.emit)
        
        top_row_layout.addWidget(self.dev_type_label)
        top_row_layout.addWidget(self.dev_type_combo)
        top_row_layout.addWidget(self.refresh_button)
        top_row_layout.addWidget(self.comm_button)
        top_row_layout.addWidget(self.refresh_status_label)
        top_row_layout.addWidget(self.stop_task_button)
        top_row_layout.addWidget(self.resume_task_button)
        top_row_layout.addWidget(self.clear_history_button)
        top_row_layout.addStretch()
        
        parent_layout.addLayout(top_row_layout)
        
    def create_monitor_control(self, parent_layout):
        """创建监控控制区域（查询间隔后紧接查询相关勾选，单行排布无空行）"""
        self.monitor_group = QGroupBox("监控控制")
        monitor_layout = QVBoxLayout(self.monitor_group)
        monitor_layout.setSpacing(4)
        controls_row = QHBoxLayout()
        controls_row.setSpacing(6)
        
        self.start_monitor_button = QPushButton("开始监控")
        self.start_monitor_button.clicked.connect(self.on_start_monitor_clicked)
        
        self.stop_monitor_button = QPushButton("停止监控")
        self.stop_monitor_button.clicked.connect(self.stop_monitor_clicked.emit)
        self.stop_monitor_button.setEnabled(False)
        
        self.delay_label = QLabel("查询间隔(秒):")
        self.delay_spin = QSpinBox()
        self.delay_spin.setRange(10, 10000)  # 增加范围到10-100000秒
        self.delay_spin.setValue(60)
        self.delay_spin.setMinimumWidth(100)  # 增加输入框宽度
        # 添加值验证
        self.delay_spin.valueChanged.connect(self.validate_delay_input)
        
        # 添加监控选项
        self.monitor_time_check = QCheckBox("监控设备时间")
        self.monitor_time_check.setChecked(True)
        self.monitor_boot_check = QCheckBox("监控启动时间")
        self.monitor_boot_check.setChecked(True)
        self.monitor_start_count_check = QCheckBox("监控播放器启动次数")
        self.monitor_start_count_check.setChecked(True)
        self.monitor_screenshot_check = QCheckBox("获取运行画面")
        self.monitor_screenshot_check.setChecked(True)

        # 添加截图存储位置自定义按钮
        self.screenshot_path_button = QPushButton("截图存储位置")
        self.screenshot_path_button.clicked.connect(self.on_screenshot_path_clicked)
        self.screenshot_path = "./output/screenshot"  # 默认路径


        controls_row.addWidget(self.start_monitor_button)
        controls_row.addWidget(self.stop_monitor_button)
        controls_row.addWidget(self.delay_label)
        controls_row.addWidget(self.delay_spin)
        controls_row.addWidget(self.monitor_time_check)
        controls_row.addWidget(self.monitor_boot_check)
        controls_row.addWidget(self.monitor_start_count_check)
        controls_row.addWidget(self.monitor_screenshot_check)
        controls_row.addWidget(self.screenshot_path_button)
        controls_row.addStretch()
        monitor_layout.addLayout(controls_row)
        
        parent_layout.addWidget(self.monitor_group)
        
    def create_action_groups(self, parent_layout):
        """创建查询/控制区域：按功能分组为两列，避免按钮无限横向堆叠。"""
        columns_layout = QHBoxLayout()
        columns_layout.setSpacing(8)

        left_column = QVBoxLayout()
        left_column.setSpacing(6)
        left_column.addWidget(self._build_query_group())
        left_column.addWidget(self._build_program_group())
        left_column.addStretch()

        right_column = QVBoxLayout()
        right_column.setSpacing(6)
        right_column.addWidget(self._build_maintenance_group())
        right_column.addWidget(self._build_service_group())
        right_column.addStretch()

        columns_layout.addLayout(left_column, 1)
        columns_layout.addLayout(right_column, 1)
        parent_layout.addLayout(columns_layout)

    @staticmethod
    def _danger_button(text, tooltip=None):
        """创建危险/不可逆操作按钮（红色边框与文字区分于常规查询）。"""
        button = QPushButton(text)
        if tooltip:
            button.setToolTip(tooltip)
        button.setProperty("danger", True)
        return button

    @staticmethod
    def _stretch_columns(grid, count):
        for column in range(count):
            grid.setColumnStretch(column, 1)

    def _build_query_group(self):
        """「查询」：常规只读查询与结果导出（按频率排序）。"""
        self.query_group = QGroupBox("查询")
        grid = QGridLayout(self.query_group)
        grid.setHorizontalSpacing(6)
        grid.setVerticalSpacing(4)

        self.query_all_button = QPushButton("查询全部信息")
        self.query_all_button.clicked.connect(lambda: self.query_selected_clicked.emit("all"))

        self.query_time_button = QPushButton("设备时间")
        self.query_time_button.clicked.connect(lambda: self.query_selected_clicked.emit("time"))

        self.query_boot_button = QPushButton("启动时间")
        self.query_boot_button.clicked.connect(lambda: self.query_selected_clicked.emit("boot_time"))

        self.query_start_count_button = QPushButton("播放器启动次数")
        self.query_start_count_button.clicked.connect(lambda: self.query_selected_clicked.emit("start_count"))

        self.query_sum_switch_button = QPushButton("开关机次数")
        self.query_sum_switch_button.clicked.connect(lambda: self.query_selected_clicked.emit("sum_switch"))

        self.export_query_results_button = QPushButton("导出查询结果")
        self.export_query_results_button.setToolTip(
            "把最近一次「查询全部信息」的结果导出为 xlsx（默认 output/excel，可另选保存位置）\n"
            "查询任务结束时也会自动保存一份")
        self.export_query_results_button.clicked.connect(
            self.export_query_results_clicked.emit)

        grid.addWidget(self.query_all_button, 0, 0)
        grid.addWidget(self.query_time_button, 0, 1)
        grid.addWidget(self.query_boot_button, 0, 2)
        grid.addWidget(self.query_start_count_button, 1, 0)
        grid.addWidget(self.query_sum_switch_button, 1, 1)
        grid.addWidget(self.export_query_results_button, 1, 2)
        self._stretch_columns(grid, 3)
        return self.query_group

    def _build_program_group(self):
        """「节目」：下发与导出节目（写设备，属高风险操作）。"""
        self.program_group = QGroupBox("节目")
        grid = QGridLayout(self.program_group)
        grid.setHorizontalSpacing(6)
        grid.setVerticalSpacing(4)

        self.query_upgrade_program_button = self._danger_button(
            "发送节目",
            "旧「发送节目」（仅 Android）：ADB 推包 + 解压 + 重启播放器\n"
            "需要先开启 Android 设备的 ADB；会覆盖设备当前节目\n"
            "Linux 设备请改用「协议发送节目」")
        self.query_upgrade_program_button.clicked.connect(
            lambda: self.query_selected_clicked.emit("upgrade_program"))

        # 协议发送节目：按设备类型自动选链路（Android PlayTask / Linux SDK1）
        self._protocol_send_tooltip = (
            "通过协议下发节目（结构 + 素材 md5 校验）：\n"
            "  Android → MagicPlayer PlayTask 协议（TCP 10001）\n"
            "  Linux 常规系列 → SDK1 文件更新协议（TCP 9527）；"
            "协议不可用时回落 SSH 导入（需要设备密码）\n"
            "Android 与 Linux 混合选中时请拆分后分别发送\n"
            "提示：协议发送节目不需要开启 ADB；会覆盖设备当前节目")
        self.protocol_program_button = self._danger_button(
            "协议发送节目", self._protocol_send_tooltip)
        self.protocol_program_button.clicked.connect(self.protocol_program_clicked.emit)

        # 节目导出：发送节目的逆向（机组当前节目打包拉回本地，可再用于发送）
        self.export_program_button = QPushButton("导出节目")
        self.export_program_button.setToolTip(
            "把选中设备上的当前节目打包为 project.tar.gz 拉回本地并解析\n"
            "落盘：<导出目录>/<设备ID>/project.tar.gz")
        self.export_program_button.clicked.connect(self.export_program_clicked.emit)

        grid.addWidget(self.query_upgrade_program_button, 0, 0)
        grid.addWidget(self.protocol_program_button, 0, 1)
        grid.addWidget(self.export_program_button, 0, 2)
        self._stretch_columns(grid, 3)
        return self.program_group

    def _build_maintenance_group(self):
        """「设置」：截图/校时/日志/初始化（危险操作在后并标红）。"""
        self.maintenance_group = QGroupBox("设置")
        grid = QGridLayout(self.maintenance_group)
        grid.setHorizontalSpacing(6)
        grid.setVerticalSpacing(4)

        self.query_screenshot_button = QPushButton("截图")
        self.query_screenshot_button.setToolTip("捕获选中设备的当前屏幕画面并保存到截图目录")
        self.query_screenshot_button.clicked.connect(
            lambda: self.query_selected_clicked.emit("screenshot"))

        # 截图预览：读该设备最新存档，没有就协议抓一张（单图窗口，可窗口内重截）
        self.preview_screenshot_button = QPushButton("预览截图")
        self.preview_screenshot_button.setToolTip(
            "预览选中设备的截图：有存档直接显示，无存档自动协议截图一张\n"
            "一次只预览 1 台设备")
        self.preview_screenshot_button.clicked.connect(self.preview_screenshot_clicked.emit)

        self.query_set_time_button = QPushButton("校时")
        self.query_set_time_button.setToolTip("校准选中设备的系统时间（会修改设备时间）")
        self.query_set_time_button.clicked.connect(
            lambda: self.query_selected_clicked.emit("check_time"))

        self.query_output_log_button = QPushButton("导出开关机日志")
        self.query_output_log_button.setToolTip("导出选中设备的开关机日志文件")
        self.query_output_log_button.clicked.connect(
            lambda: self.query_selected_clicked.emit("output_log"))

        self.query_count_init_button = self._danger_button(
            "开关机初始化",
            "向选中设备推送开关机初始化文件并创建标记（会修改设备上的计数配置）")
        self.query_count_init_button.clicked.connect(
            lambda: self.query_selected_clicked.emit("count_init"))

        self.query_clean_switch_button = self._danger_button(
            "清空开关机次数",
            "清空选中设备上的开关机次数记录（不可恢复）")
        self.query_clean_switch_button.clicked.connect(
            lambda: self.query_selected_clicked.emit("clean_switch"))

        grid.addWidget(self.query_screenshot_button, 0, 0)
        grid.addWidget(self.preview_screenshot_button, 0, 1)
        grid.addWidget(self.query_set_time_button, 0, 2)
        grid.addWidget(self.query_output_log_button, 1, 0)
        grid.addWidget(self.query_count_init_button, 1, 1)
        grid.addWidget(self.query_clean_switch_button, 1, 2)
        self._stretch_columns(grid, 3)
        return self.maintenance_group

    def _build_service_group(self):
        """「运维服务」：ADB（仅 Android）与 SSH（Android/Linux）开关（关闭属高风险）。

        两组排在同一行：组内「开启 → 时长 → 关闭」紧邻，四个按钮与两个输入框
        统一等宽对齐；不再用列 stretch 把开启/关闭拉到两端留出大片空白。
        """
        self.service_group = QGroupBox("运维服务")
        row_layout = QHBoxLayout(self.service_group)
        row_layout.setSpacing(4)
        row_layout.setAlignment(Qt.AlignmentFlag.AlignLeft)

        # 协议下发 Set Development 开/关 ADB（仅 Android 设备；选择变化由主窗口刷新可用性）
        self._enable_adb_tooltip = (
            "通过协议 Set Development 开启选中 Android 设备的 ADB（usb,tcp）\n"
            "时长按秒输入（非负整数）\n"
            "提示：仅旧「发送节目」（adb 推包+解压+重启播放器）需要开启 ADB；"
            "「协议发送节目」不需要开启 ADB")
        self.enable_adb_button = QPushButton("开启ADB")
        self.enable_adb_button.setToolTip(self._enable_adb_tooltip)
        self.enable_adb_button.clicked.connect(self.enable_adb_clicked.emit)

        self.adb_duration_label = QLabel("ADB:")
        self.adb_duration_label.setToolTip("ADB 开启时长（秒，非负整数）")
        self.adb_duration_edit = QLineEdit("0")
        self.adb_duration_edit.setToolTip("ADB 开启时长（秒，非负整数）")

        self._disable_adb_tooltip = (
            "通过协议 Set Development 关闭选中 Android 设备的 ADB（adbTimer=1）\n"
            "仅选中设备全部为 Android 时可用；关闭后旧「发送节目」不可用")
        self.disable_adb_button = self._danger_button("关闭ADB", self._disable_adb_tooltip)
        self.disable_adb_button.clicked.connect(self.disable_adb_clicked.emit)

        # SSH 开关：Android 走 MagicPlayer Set Development（TCP 10001），
        # Linux 常规系列（含 Q910）走 SDK 1.0 SetSshEnable（TCP 9527）；按设备类型分别判断
        self._enable_ssh_tooltip = (
            "开启选中设备的 SSH（按设备类型自动适配协议）：\n"
            "  Android → MagicPlayer Set Development（TCP 10001，加密优先、失败明文重试一次）\n"
            "  Linux 常规系列（含 Q910） → SDK 1.0 SetSshEnable（TCP 9527，AES 受保护通道）\n"
            "支持 Android 与 Linux 混合选择")
        self.enable_ssh_button = QPushButton("开启SSH")
        self.enable_ssh_button.setToolTip(self._enable_ssh_tooltip)
        self.enable_ssh_button.clicked.connect(self.enable_ssh_clicked.emit)

        self.ssh_duration_label = QLabel("SSH:")
        self.ssh_duration_label.setToolTip("SSH 开启时长（秒，非负整数）")
        self.ssh_duration_edit = QLineEdit("0")
        self.ssh_duration_edit.setToolTip("SSH 开启时长（秒，非负整数）")

        self._disable_ssh_tooltip = (
            "关闭选中设备的 SSH（按设备类型自动适配协议）：\n"
            "  Android → MagicPlayer Set Development（TCP 10001，sshEnable=false）\n"
            "  Linux 常规系列（含 Q910） → SDK 1.0 SetSshEnable（TCP 9527，sshEnable=false, sshTimer=0）\n"
            "支持 Android 与 Linux 混合选择\n"
            "关闭后将无法通过 SSH 访问设备")
        self.disable_ssh_button = self._danger_button("关闭SSH", self._disable_ssh_tooltip)
        self.disable_ssh_button.clicked.connect(self.disable_ssh_clicked.emit)

        buttons = (
            self.enable_adb_button, self.disable_adb_button,
            self.enable_ssh_button, self.disable_ssh_button,
        )
        records = (self.adb_duration_edit, self.ssh_duration_edit)
        control_width = max(button.sizeHint().width() for button in buttons)
        control_height = max(widget.sizeHint().height() for widget in (*buttons, *records))
        for widget in (*buttons, *records):
            widget.setFixedWidth(control_width)
            widget.setFixedHeight(control_height)
        for label in (self.adb_duration_label, self.ssh_duration_label):
            label.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Preferred)

        for widget in (self.enable_adb_button, self.adb_duration_label,
                       self.adb_duration_edit, self.disable_adb_button):
            row_layout.addWidget(widget)
        row_layout.addSpacing(10)
        for widget in (self.enable_ssh_button, self.ssh_duration_label,
                       self.ssh_duration_edit, self.disable_ssh_button):
            row_layout.addWidget(widget)
        return self.service_group

    # ---------------------------------------------------------------- 能力使能

    def _setup_capabilities(self):
        """注册「能力 → 控件」映射与初始状态（无选中设备时按能力置灰并说明原因）。"""
        self._capabilities = {
            CAP_COMMON: {'eligible': True, 'reason': ''},
            CAP_START_COUNT: {'eligible': False, 'reason': '请先勾选设备'},
            CAP_SCREENSHOT: {'eligible': False, 'reason': '请先勾选设备'},
            CAP_PROTOCOL_PROGRAM: {'eligible': False, 'reason': '请先勾选 Android 或 Linux 常规系列设备'},
            CAP_SEND_PROGRAM: {'eligible': False, 'reason': '请先勾选 Android 设备'},
            CAP_EXPORT_PROGRAM: {'eligible': False, 'reason': '请先勾选设备'},
            CAP_COUNT_INIT: {'eligible': False, 'reason': '请先勾选设备'},
            CAP_ADB_CONTROLS: {'eligible': False, 'reason': '请先勾选 Android 设备'},
            CAP_SSH_CONTROLS: {'eligible': False, 'reason': '请先勾选 Android 或 Linux 常规系列设备'},
            CAP_CLEAR_HISTORY: {'eligible': True, 'reason': ''},
        }
        self._capability_widgets = {
            CAP_COMMON: [
                self.query_all_button, self.query_time_button, self.query_boot_button,
                self.query_sum_switch_button, self.export_query_results_button,
                self.query_set_time_button, self.query_output_log_button,
                self.query_clean_switch_button, self.comm_button,
            ],
            CAP_START_COUNT: [self.query_start_count_button],
            CAP_SCREENSHOT: [self.query_screenshot_button, self.preview_screenshot_button],
            CAP_PROTOCOL_PROGRAM: [self.protocol_program_button],
            CAP_SEND_PROGRAM: [self.query_upgrade_program_button],
            CAP_EXPORT_PROGRAM: [self.export_program_button],
            CAP_COUNT_INIT: [self.query_count_init_button],
            CAP_ADB_CONTROLS: [
                self.enable_adb_button, self.disable_adb_button, self.adb_duration_edit,
            ],
            CAP_SSH_CONTROLS: [
                self.enable_ssh_button, self.disable_ssh_button, self.ssh_duration_edit,
            ],
            CAP_CLEAR_HISTORY: [self.clear_history_button],
        }
        for widgets in self._capability_widgets.values():
            for widget in widgets:
                self._base_tooltips[widget] = widget.toolTip()
        self._apply_enabled_state()

    def set_capability_enabled(self, capability, enabled, reason=""):
        """更新某个能力对应控件的可用性；``reason`` 禁用时为原因，可用时为提示。"""
        state = self._capabilities.get(capability)
        if state is None:
            return
        new_reason = '' if enabled else (reason or '')
        new_notice = (reason or '') if enabled else ''
        if (state['eligible'] == bool(enabled) and state['reason'] == new_reason
                and state.get('notice', '') == new_notice):
            return
        state['eligible'] = bool(enabled)
        state['reason'] = new_reason
        state['notice'] = new_notice
        self._apply_enabled_state()
        self.status_message.emit(self.capability_status_text())

    def capability_status_text(self):
        """当前被禁用能力的原因与可用能力提示汇总（供状态栏展示）。"""
        grouped = {}
        notices = []
        for capability in _CAPABILITY_STATUS_ORDER:
            state = self._capabilities.get(capability)
            if not state:
                continue
            label = _CAPABILITY_LABELS.get(capability, capability)
            if state.get('eligible'):
                notice = (state.get('notice') or '').strip()
                if notice:
                    notices.append(f"{label}：{notice}")
                continue
            reason = (state.get('reason') or '当前设备不支持该操作').strip()
            grouped.setdefault(reason, []).append(label)
        disabled = "；".join(
            f"{'、'.join(labels)}（{reason}）" for reason, labels in grouped.items())
        parts = [f"部分操作不可用：{disabled}"] if disabled else []
        parts.extend(notices)
        return "；".join(parts)

    def set_scan_running(self, scanning):
        """设备列表扫描进行中：禁用发起类操作，防止扫描/任务并发与半张表操作。"""
        scanning = bool(scanning)
        if self._scanning == scanning:
            return
        self._scanning = scanning
        self._apply_enabled_state()

    def _apply_scan_controls(self):
        """扫描按钮与筛选入口：扫描/任务中不可再次发起；筛选变更在扫描中允许并合并。"""
        busy_task = self._monitoring or self._task_running
        self.refresh_button.setEnabled(not (busy_task or self._scanning))
        self.dev_type_combo.setEnabled(not busy_task)

    def _apply_enabled_state(self):
        """统一计算可用性：能力本身可用 && 当前未在监控/执行任务/扫描设备。"""
        busy_task = self._monitoring or self._task_running
        busy = busy_task or self._scanning
        for capability, widgets in self._capability_widgets.items():
            state = self._capabilities.get(capability, {})
            enabled = bool(state.get('eligible', True)) and not busy
            for widget in widgets:
                widget.setEnabled(enabled)
        self.start_monitor_button.setEnabled(not busy)
        self.stop_task_button.setEnabled(self._task_running or self._monitoring)
        self.resume_task_button.setEnabled(self._resume_available and not busy)
        self._apply_scan_controls()
        busy_reason = "监控或任务进行中" if busy_task else "设备列表扫描进行中"
        self._refresh_tooltips(busy, busy_reason)

    def _refresh_tooltips(self, busy, busy_reason="监控或任务进行中"):
        """把禁用原因写回 tooltip，避免按钮静默置灰。"""
        for capability, widgets in self._capability_widgets.items():
            state = self._capabilities.get(capability, {})
            eligible = bool(state.get('eligible', True))
            reason = (state.get('reason') or '').strip()
            for widget in widgets:
                base = self._base_tooltips.get(widget, '')
                lines = [base] if base else []
                if not eligible:
                    lines.append(f"当前不可用：{reason or '当前设备不支持该操作'}")
                else:
                    notice = (state.get('notice') or '').strip()
                    if notice:
                        lines.append(notice)
                    if busy:
                        lines.append(f"当前不可用：{busy_reason}")
                widget.setToolTip("\n".join(lines))

    # ---------------------------------------------------------------- 任务反馈

    def set_task_running(self, running):
        """任务是否在进行中：控制「中断任务」，并暂时禁用所有操作按钮。"""
        running = bool(running)
        if self._task_running == running:
            return
        self._task_running = running
        self._apply_enabled_state()

    def set_first_check_running(self, running):
        """首次监控检查期间禁用操作按钮；中断走「中断任务」，不启用「停止监控」。"""
        self.set_monitor_status(bool(running))
        if running:
            self.stop_monitor_button.setEnabled(False)

    def set_protocol_send_enabled(self, enabled, reason=""):
        """设置「协议发送节目」是否可用；``reason`` 禁用时为原因，可用时为提示。"""
        self._protocol_send_eligible = bool(enabled)
        self.set_capability_enabled(CAP_PROTOCOL_PROGRAM, enabled, reason)

    def set_adb_controls_enabled(self, enabled, reason=""):
        """设置「开启/关闭 ADB」按钮可用性；``reason`` 写入 tooltip 说明原因。"""
        self._adb_controls_eligible = bool(enabled)
        self.set_capability_enabled(CAP_ADB_CONTROLS, enabled, reason)

    def adb_duration_text(self):
        """ADB 时长输入框原文（秒）。"""
        return self.adb_duration_edit.text()

    def set_ssh_controls_enabled(self, enabled, reason=""):
        """设置「开启/关闭 SSH」按钮可用性；``reason`` 写入 tooltip 说明原因。"""
        self._ssh_controls_eligible = bool(enabled)
        self.set_capability_enabled(CAP_SSH_CONTROLS, enabled, reason)

    def ssh_duration_text(self):
        """SSH 时长输入框原文（秒）。"""
        return self.ssh_duration_edit.text()

    def set_resume_available(self, available, count=0):
        """是否有可续跑的上一个任务（按钮文案带剩余台数）。"""
        self._resume_available = bool(available)
        self._resume_count = count
        self.resume_task_button.setText(
            f"继续执行上一个任务（剩余 {count} 台）" if available and count
            else "继续执行上一个任务")
        self._apply_enabled_state()
        
    def on_dev_type_changed(self, text):
        """设备类型改变时的处理"""
        self.dev_type = text
        self.dev_type_changed.emit(text)
        
    def on_start_monitor_clicked(self):
        """开始监控按钮点击事件"""
        delay_time = self.delay_spin.value()
        monitor_time = self.monitor_time_check.isChecked()
        monitor_boot = self.monitor_boot_check.isChecked()
        monitor_start_count = self.monitor_start_count_check.isChecked()
        capture_screenshot = self.monitor_screenshot_check.isChecked()
        screenshot_path = self.screenshot_path

        self.start_monitor_clicked.emit(
            delay_time, monitor_time, monitor_boot, monitor_start_count,
            capture_screenshot, screenshot_path
        )
        
    def validate_delay_input(self):
        """验证查询间隔输入有效性"""
        value = self.delay_spin.value()
        # 确保输入在有效范围内
        if value < 10 or value > 86400:
            self.delay_spin.setValue(60)  # 非法输入默认使用60秒
            return False
        return True
        
    def set_monitor_status(self, is_monitoring):
        """设置监控状态"""
        self._monitoring = bool(is_monitoring)
        
        # 禁用/启用监控控制区域的所有按钮和复选框
        self.delay_spin.setEnabled(not is_monitoring)
        self.monitor_time_check.setEnabled(not is_monitoring)
        self.monitor_boot_check.setEnabled(not is_monitoring)
        self.monitor_start_count_check.setEnabled(not is_monitoring)
        self.monitor_screenshot_check.setEnabled(not is_monitoring)
        self.screenshot_path_button.setEnabled(not is_monitoring)
        
        # 开始/停止监控按钮 + 刷新/筛选入口 + 查询/控制区域按统一状态刷新
        self.stop_monitor_button.setEnabled(is_monitoring)
        self._apply_enabled_state()
        
    def on_screenshot_path_clicked(self):
        """截图存储位置选择按钮点击事件"""
        options = (QFileDialog.Option.ShowDirsOnly
                   | QFileDialog.Option.DontResolveSymlinks)
        
        directory = QFileDialog.getExistingDirectory(
            self, "选择截图存储位置", 
            self.screenshot_path, 
            options=options
        )
        
        if directory:
            self.screenshot_path = directory
            self.update_refresh_status(f"截图存储位置已设置为: {directory}")
    
    def update_refresh_status(self, status, is_error=False, is_warning=False):
        """更新刷新状态标签"""
        self.refresh_status_label.setText(status)
        if is_error:
            self.refresh_status_label.setStyleSheet("color: red;")
        elif is_warning:
            self.refresh_status_label.setStyleSheet("color: orange;")
        else:
            self.refresh_status_label.setStyleSheet("color: green;")
