import asyncio
import os
from datetime import datetime, date
from decimal import Decimal
from typing import Any, Dict, List, Optional

from dotenv import load_dotenv
from mcp.server.fastmcp import FastMCP

from vnpy_ctp import CtpGateway
from vnpy.event import EventEngine
from vnpy.trader.engine import MainEngine
from vnpy.trader.object import (
    SubscribeRequest,
    OrderRequest,
    CancelRequest,
    OrderData,
    AccountData,
    PositionData,
    TickData,
    Direction,
    OrderType,
    Offset,
    Exchange,
)

# Load .env file from same directory as this script
load_dotenv(os.path.join(os.path.dirname(__file__), ".env"))


def load_ctp_config_from_env() -> dict:
    """Load CTP connection config from environment variables."""
    return {
        "用户名": os.getenv("CTP_USERNAME", ""),
        "密码": os.getenv("CTP_PASSWORD", ""),
        "经纪商代码": os.getenv("CTP_BROKER_CODE", ""),
        "交易服务器": os.getenv("CTP_TRADING_SERVER", ""),
        "行情服务器": os.getenv("CTP_MARKET_SERVER", ""),
        "产品名称": os.getenv("CTP_PRODUCT_NAME", "ctp_mcp"),
        "授权编码": os.getenv("CTP_AUTH_CODE", ""),
        "产品信息": os.getenv("CTP_PRODUCT_INFO", ""),
    }


mcp = FastMCP("ctp_mcp")

_CONNECTED = False


class VnpyContext:
    """Holds vn.py engine/gateway state and provides thread-safe operations."""

    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._gateway_lock = asyncio.Lock()
        self.event_engine: Optional[EventEngine] = None
        self.main_engine: Optional[MainEngine] = None
        self.gateway_name: str = "ctp_gateway"

    async def ensure_initialized(self) -> None:
        if self.event_engine and self.main_engine:
            return
        async with self._lock:
            if self.event_engine and self.main_engine:
                return
            self.event_engine = EventEngine()
            self.main_engine = MainEngine(self.event_engine)
            self.main_engine.add_gateway(CtpGateway, self.gateway_name)

    async def _to_thread(self, func, *args, **kwargs):
        async with self._gateway_lock:
            return await asyncio.to_thread(func, *args, **kwargs)

    async def connect(self, setting: Dict[str, Any]) -> str:
        global _CONNECTED
        await self.ensure_initialized()
        assert self.main_engine is not None

        # Validate required fields
        required = ["用户名", "密码", "经纪商代码", "交易服务器", "行情服务器"]
        missing = [k for k in required if not setting.get(k)]
        if missing:
            raise ValueError(
                f"缺少必填配置项: {', '.join(missing)}。"
                f"可通过 .env 文件或 connect() 参数提供。"
            )

        gateway = self.main_engine.gateways[self.gateway_name]
        await self._to_thread(gateway.connect, setting)
        _CONNECTED = True
        return "connected"

    async def close(self) -> str:
        global _CONNECTED
        if not self.main_engine:
            return "already_closed"
        gateway = self.main_engine.gateways.get(self.gateway_name)
        if gateway and hasattr(gateway, "close"):
            await self._to_thread(gateway.close)
        await self._to_thread(self.main_engine.close)
        self.main_engine = None
        self.event_engine = None
        _CONNECTED = False
        return "closed"

    async def query_account(self) -> List[Dict[str, Any]]:
        if not _CONNECTED:
            raise RuntimeError("CTP 未连接，请先调用 connect()")
        await self.ensure_initialized()
        assert self.main_engine is not None
        await self._to_thread(self.main_engine.gateways[self.gateway_name].query_account)
        accounts: List[AccountData] = await self._to_thread(self.main_engine.get_all_accounts)
        return [serialize_dataclass(a) for a in accounts]

    async def query_position(self) -> List[Dict[str, Any]]:
        if not _CONNECTED:
            raise RuntimeError("CTP 未连接，请先调用 connect()")
        await self.ensure_initialized()
        assert self.main_engine is not None
        await self._to_thread(self.main_engine.gateways[self.gateway_name].query_position)
        positions: List[PositionData] = await self._to_thread(self.main_engine.get_all_positions)
        return [serialize_dataclass(p) for p in positions]

    async def subscribe(self, symbol: str, exchange: str) -> str:
        if not _CONNECTED:
            raise RuntimeError("CTP 未连接，请先调用 connect()")
        await self.ensure_initialized()
        assert self.main_engine is not None
        exchange_enum = parse_exchange(exchange)
        req = SubscribeRequest(symbol=symbol, exchange=exchange_enum)
        await self._to_thread(self.main_engine.subscribe, req, self.gateway_name)
        return "subscribed"

    async def get_tick(self, vt_symbol: Optional[str] = None, symbol: Optional[str] = None, exchange: Optional[str] = None) -> Optional[Dict[str, Any]]:
        if not _CONNECTED:
            raise RuntimeError("CTP 未连接，请先调用 connect()")
        await self.ensure_initialized()
        assert self.main_engine is not None
        if not vt_symbol:
            if not (symbol and exchange):
                raise ValueError("Provide either vt_symbol or both symbol and exchange")
            vt_symbol = f"{symbol}.{parse_exchange(exchange).value}"
        tick: Optional[TickData] = await self._to_thread(self.main_engine.get_tick, vt_symbol)
        return serialize_dataclass(tick) if tick else None

    async def send_order(
        self,
        symbol: str,
        exchange: str,
        direction: str,
        order_type: str,
        volume: float,
        price: float,
        offset: str = "OPEN",
        reference: Optional[str] = None,
    ) -> Dict[str, Any]:
        if not _CONNECTED:
            raise RuntimeError("CTP 未连接，请先调用 connect()")
        await self.ensure_initialized()
        assert self.main_engine is not None
        req = OrderRequest(
            symbol=symbol,
            exchange=parse_exchange(exchange),
            direction=parse_direction(direction),
            type=parse_order_type(order_type),
            volume=volume,
            price=price,
            offset=parse_offset(offset),
            reference=reference or "",
        )
        orderids: List[OrderData] = await self._to_thread(self.main_engine.send_order, req, self.gateway_name)
        return serialize_dataclass(orderids) if orderids else {"error": "send_order returned None"}

    async def get_orders(self) -> List[Dict[str, Any]]:
        if not _CONNECTED:
            raise RuntimeError("CTP 未连接，请先调用 connect()")
        await self.ensure_initialized()
        assert self.main_engine is not None
        orders: List[OrderData] = await self._to_thread(self.main_engine.get_all_orders)
        return [serialize_dataclass(o) for o in orders]

    async def cancel_order(self, orderid: str, symbol: str, exchange: str) -> Any:
        if not _CONNECTED:
            raise RuntimeError("CTP 未连接，请先调用 connect()")
        if not orderid:
            raise ValueError("orderid 为必填参数，请提供要撤销的订单ID")
        await self.ensure_initialized()
        assert self.main_engine is not None
        req = CancelRequest(orderid=orderid, symbol=symbol, exchange=parse_exchange(exchange))
        return await self._to_thread(self.main_engine.cancel_order, req, self.gateway_name)


ctx = VnpyContext()


def parse_exchange(s: str) -> Exchange:
    s = s.strip().upper()
    try:
        return Exchange[s]
    except Exception:
        return Exchange(s)


def parse_direction(s: str) -> Direction:
    s = s.strip().upper()
    try:
        return Direction[s]
    except Exception:
        return Direction(s)


def parse_order_type(s: str) -> OrderType:
    s = s.strip().upper()
    try:
        return OrderType[s]
    except Exception:
        return OrderType(s)


def parse_offset(s: str) -> Offset:
    s = s.strip().upper()
    try:
        return Offset[s]
    except Exception:
        return Offset(s)


def serialize_dataclass(obj: Any) -> Any:
    """Recursively serialize a dataclass to JSON-compatible dict.

    Handles Enum, datetime, date, Decimal, and nested dataclasses.
    """
    if obj is None:
        return None
    if isinstance(obj, (str, int, float, bool)):
        return obj
    if isinstance(obj, (datetime, date)):
        return obj.isoformat()
    if isinstance(obj, Decimal):
        return float(obj)
    if isinstance(obj, list):
        return [serialize_dataclass(i) for i in obj]
    if isinstance(obj, dict):
        return {k: serialize_dataclass(v) for k, v in obj.items()}
    # Enum
    if hasattr(obj, "value"):
        return obj.value
    # Dataclass or object with __dict__
    if hasattr(obj, "__dict__") or hasattr(obj, "__dataclass_fields__"):
        d = {}
        data = vars(obj) if hasattr(obj, "__dict__") else obj.__dict__
        for k, v in data.items():
            d[k] = serialize_dataclass(v)
        return d
    # Fallback
    return str(obj)


# ---------------------------------------------------------------------------
# MCP Tools
# ---------------------------------------------------------------------------


@mcp.tool()
async def connect(
    username: Optional[str] = None,
    password: Optional[str] = None,
    broker_code: Optional[str] = None,
    trading_server: Optional[str] = None,
    market_server: Optional[str] = None,
    product_name: Optional[str] = None,
    auth_code: Optional[str] = None,
    product_info: Optional[str] = None,
) -> str:
    """连接到CTP柜台。

    未提供的参数将从 .env 文件读取默认值。
    首次连接时自动初始化 vn.py 引擎。

    Args:
        username: CTP 账户登录名
        password: CTP 账户密码
        broker_code: 经纪商代码 (仿真环境通常为 9999)
        trading_server: 交易服务器前置地址 (如 tcp://180.168.146.187:10130)
        market_server: 行情服务器前置地址 (如 tcp://180.168.146.187:10131)
        product_name: 产品名称 (默认 ctp_mcp)
        auth_code: 授权编码
        product_info: 产品信息
    """
    env_config = load_ctp_config_from_env()
    overrides = {
        "用户名": username,
        "密码": password,
        "经纪商代码": broker_code,
        "交易服务器": trading_server,
        "行情服务器": market_server,
        "产品名称": product_name,
        "授权编码": auth_code,
        "产品信息": product_info,
    }
    setting = {}
    for ctp_key, value in overrides.items():
        if value is not None:
            setting[ctp_key] = value
        else:
            setting[ctp_key] = env_config.get(ctp_key, "")
    return await ctx.connect(setting)


@mcp.tool()
async def show_config() -> Dict[str, str]:
    """显示当前CTP配置状态（密码脱敏）。"""
    env_config = load_ctp_config_from_env()
    masked = {}
    for k, v in env_config.items():
        if k == "密码" and v:
            masked[k] = v[:2] + "*" * (len(v) - 2) if len(v) > 2 else "***"
        else:
            masked[k] = v
    masked["已连接"] = "是" if _CONNECTED else "否"
    return masked


@mcp.tool()
async def close() -> str:
    """断开CTP连接，关闭 vn.py MainEngine 并释放资源。"""
    return await ctx.close()


@mcp.tool()
async def query_account() -> List[Dict[str, Any]]:
    """查询并返回账户资金列表。需要先 connect。"""
    return await ctx.query_account()


@mcp.tool()
async def query_position() -> List[Dict[str, Any]]:
    """查询并返回持仓列表。需要先 connect。"""
    return await ctx.query_position()


@mcp.tool()
async def subscribe(symbol: str, exchange: str) -> str:
    """订阅行情 (如 c2601@DCE)。需要先 connect。"""
    return await ctx.subscribe(symbol, exchange)


@mcp.tool()
async def get_tick(vt_symbol: Optional[str] = None, symbol: Optional[str] = None, exchange: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """获取最新tick行情 (如 c2601.DCE 或 symbol+exchange)。需要先 connect。"""
    return await ctx.get_tick(vt_symbol, symbol, exchange)


@mcp.tool()
async def send_order(
    symbol: str,
    exchange: str,
    direction: str,
    order_type: str,
    volume: float,
    price: float,
    offset: str = "OPEN",
    reference: Optional[str] = None,
) -> Dict[str, Any]:
    """发送交易指令。需要先 connect。

    返回下单结果 (vt_orderid)。

    Args:
        symbol: 合约代码 (如 c2601)
        exchange: 交易所代码 (如 DCE)
        direction: 方向 (LONG=多, SHORT=空)
        order_type: 订单类型 (LIMIT=限价, MARKET=市价)
        volume: 数量 (手)
        price: 价格
        offset: 开平 (OPEN=开仓, CLOSE=平仓, CLOSETODAY=平今, CLOSEYESTERDAY=平昨)
        reference: 自定义引用
    """
    return await ctx.send_order(symbol, exchange, direction, order_type, volume, price, offset, reference)


@mcp.tool()
async def get_orders() -> List[Dict[str, Any]]:
    """返回当前引擎已知的所有订单。需要先 connect。"""
    return await ctx.get_orders()


@mcp.tool()
async def cancel_order(orderid: str, symbol: str, exchange: str) -> Any:
    """撤销指定订单。需要先 connect。

    Args:
        orderid: 要撤销的订单ID (必填)
        symbol: 合约代码
        exchange: 交易所代码
    """
    return await ctx.cancel_order(orderid, symbol, exchange)


def main() -> None:
    mcp.run()


if __name__ == "__main__":
    main()
