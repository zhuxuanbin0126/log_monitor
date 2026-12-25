"""查询结果与汇总的展示逻辑。"""

QUERY_TYPE_TEXT = {
    "all": "全部",
    "time": "设备时间",
    "boot_time": "启动时间",
    "start_count": "播放器启动次数",
    "count_init": "开关机初始化",
    "sum_switch": "开关机次数",
    "clean_switch": "清空开关机次数",
    "check_time": "校时",
    "upgrade_program": "发送节目",
    "screenshot": "截图",
    "output_log": "导出开关机日志",
}

QUERY_OPERATION_TYPES = {"all", "time", "boot_time", "start_count", "sum_switch"}

NOT_APPLICABLE_MARK = "无法获取"
"""「不适用」旧标记（兼容历史结果）。"""

NOT_APPLICABLE_MARKS = ("无法获取", "功能不支持")
"""「不适用」标记：Linux 设备无 MagicPlayer 播放器概念 → 启动次数恒为「功能不支持」。

它**不是失败**：设备本身就不具备该能力，硬算作查询失败会把 C16L 之类误判为「查询失败」。
"""

FAILURE_MARKS = ("失败", "错误")
"""真正的失败关键字（不含「无法」，避免把「不适用」误判为失败）"""



class QueryResultPresenter:
    """把查询结果字典转换为用户可读日志，并生成汇总。"""

    def __init__(self, log_callback, format_time_callback=None):
        self._log = log_callback
        self._format_time = format_time_callback or (lambda value: value)

    @staticmethod
    def is_query_operation(query_type: str) -> bool:
        return query_type in QUERY_OPERATION_TYPES

    @staticmethod
    def query_type_text(query_type: str) -> str:
        return QUERY_TYPE_TEXT.get(query_type, "未知")

    @staticmethod
    def is_success(results: dict) -> bool:
        """根据结果内容判断本次查询/操作是否成功（「不适用」不计为失败）。"""
        for value in results.values():
            if isinstance(value, dict):
                if 'error' in value:
                    return False
                continue
            if isinstance(value, str):
                if any(mark in value for mark in NOT_APPLICABLE_MARKS):
                    continue                     # 不适用：设备本就不具备该能力
                if any(mark in value for mark in FAILURE_MARKS):
                    return False
        return True

    @staticmethod
    def not_applicable_fields(results: dict) -> list:
        """返回结果中「不适用」的字段名（如 Linux 设备的 ``start_count``）。"""
        return [key for key, value in results.items()
                if isinstance(value, str)
                and any(mark in value for mark in NOT_APPLICABLE_MARKS)]

    @staticmethod
    def failure_reason(results: dict) -> str:
        """从结果字典提炼失败原因（供批次结束汇总列出 ID 与原因）。"""
        reasons = []
        for key, value in (results or {}).items():
            if isinstance(value, dict):
                error = value.get('error')
                if error:
                    reasons.append(f"{key}: {error}")
                continue
            if not isinstance(value, str):
                continue
            if any(mark in value for mark in NOT_APPLICABLE_MARKS):
                continue
            if any(mark in value for mark in FAILURE_MARKS):
                reasons.append(f"{key}: {value}")
        return "；".join(reasons) or "查询结果异常"

    def present(self, device_id: str, results: dict, elapsed=None) -> bool:
        """输出单设备结果，返回是否成功；``elapsed`` 为耗时文案，并入标题同一行。"""
        suffix = f"（耗时 {elapsed}）" if elapsed else ""
        self._log(f"\n设备 {device_id} 操作结果{suffix}:")

        if 'device_time' in results:
            self._present_device_time(results['device_time'])

        if 'boot_time' in results:
            boot_info = results['boot_time']
            if 'error' not in boot_info:
                self._log(f"运行时长: {boot_info.get('formatted_uptime', 'N/A')}")
                self._log(f"启动时间: {self._format_time(boot_info.get('boot_time', 'N/A'))}")
            else:
                self._log(f"获取启动时间失败: {boot_info['error']}", is_error=True)

        if 'start_count' in results:
            self._present_start_count(results['start_count'])

        for key in ("count_init", "sum_switch", "clean_switch", "check_time",
                    "output_log", "upgrade_program", "screenshot"):
            if key in results:
                self._log(f"设备: {results[key]}")

        return self.is_success(results)

    def _present_device_time(self, time_info: dict) -> None:
        # formatted_remote_time 已是北京时区墙钟（见 service.protocol.query_service），
        # 此处直接展示，不再手动 +8，避免与真实时间相差 8 小时
        self._log(f"设备时间: {time_info.get('formatted_remote_time', 'N/A')}")

        time_diff = int(time_info['time_diff']) if time_info.get('time_diff') != 'N/A' else 0
        self._log(f"时间差: {time_diff} 秒")
        if time_info.get('time_diff') != 'N/A' and time_diff > 120:
            self._log("警告: 设备时间与系统时间偏差超过120秒", is_warning=True)

    def _present_start_count(self, start_count) -> None:
        if isinstance(start_count, str) and any(
                mark in start_count for mark in NOT_APPLICABLE_MARKS):
            self._log(f"播放器启动次数: {start_count}"
                      "（不适用：该机型无 MagicPlayer 播放器，不计入查询失败）")
            return
        self._log(f"播放器启动次数: {start_count}")
        try:
            count = int(start_count)
        except (ValueError, TypeError):
            return
        if count > 1:
            self._log(f"警告: 播放器启动次数异常，当前值为 {count}", is_warning=True)

    def show_summary(self, current_type, total, successful, failed,
                     not_applicable=None, elapsed=None, offline=None) -> None:
        """输出查询/操作汇总（「不适用」单独一行，不计入失败）。

        汇总头与耗时行带**系统时间**；``elapsed`` 为耗时文案
        （形如 ``25.3s（17:09:37 → 17:10:02）``），方便核对单次任务执行时长。
        ``offline`` 为本轮因设备离线而未执行的 ``(id, ip, ...)`` 列表：
        单独列一行，不计入失败，也不计入成功。
        """
        is_query = self.is_query_operation(current_type)
        op_text = self.query_type_text(current_type)
        success_count = len(successful)
        fail_count = len(failed)
        na_list = list(not_applicable or [])
        offline_list = [item for item in (offline or [])
                        if isinstance(item, (list, tuple)) and len(item) >= 2]

        self._log("\n-----------------------------------------------------------------------")
        if is_query:
            self._log("查询汇总:", stamp=True)
            self._log(f"  总设备数: {total}")
            self._log(f"  查询成功: {success_count} 台")
            if na_list:
                names = ", ".join(device_id for device_id, _fields in na_list)
                self._log(f"  不适用: {len(na_list)} 台 - {names}"
                          f"（Linux 设备无播放器）",
                          is_warning=True)
            self._log(f"  查询失败: {fail_count} 台")
            if failed:
                self._log(f"  失败设备: {', '.join(failed)}", is_error=True)
            if offline_list:
                names = ", ".join(f"{item[0]}({item[1]})" for item in offline_list)
                self._log(f"  离线未完成: {len(offline_list)} 台 - {names}"
                          f"（设备恢复后可「继续执行上一个任务」）", is_warning=True)
            if elapsed:
                self._log(f"  本次耗时: {elapsed}", stamp=True)
        else:
            suffix = f"，耗时 {elapsed}" if elapsed else ""
            self._log(f"已完成 {total} 台设备的{op_text}操作{suffix}", stamp=True)
            if fail_count > 0:
                self._log(f"  操作失败: {fail_count} 台")
                self._log(f"  失败设备: {', '.join(failed)}", is_error=True)
            if offline_list:
                names = ", ".join(f"{item[0]}({item[1]})" for item in offline_list)
                self._log(f"  离线未完成: {len(offline_list)} 台 - {names}",
                          is_warning=True)
        self._log("-----------------------------------------------------------------------")
