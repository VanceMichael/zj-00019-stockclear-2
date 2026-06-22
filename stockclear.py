#!/usr/bin/env python3
import argparse
import csv
import os
import sys
from datetime import datetime, timedelta
from collections import defaultdict
from dataclasses import dataclass, field
from typing import List, Dict, Optional, Tuple
import json
import glob


@dataclass
class SupplierReturnRule:
    supplier: str
    min_remaining_days_ratio: float
    return_discount_rate: float
    shipping_borne_by: str
    max_return_ratio: float
    allowed_products: List[str] = field(default_factory=list)


@dataclass
class InventoryRecord:
    product: str
    batch: str
    production_date: datetime
    shelf_life_days: int
    location: str
    quantity: int
    source_file: str
    supplier: str = ""
    is_sealed: bool = True
    unit_cost: float = 0.0
    remaining_days: int = 0
    expiry_date: datetime = None

    def __post_init__(self):
        if self.expiry_date is None:
            self.expiry_date = self.production_date + timedelta(days=self.shelf_life_days)


@dataclass
class DirtyRecord:
    raw_data: Dict[str, str]
    source_file: str
    errors: List[str]


@dataclass
class TransferSuggestion:
    product: str
    batch: str
    from_location: str
    to_location: str
    quantity: int
    remaining_days: int
    estimated_value: float = 0.0


@dataclass
class ReturnApplication:
    product: str
    batch: str
    supplier: str
    location: str
    quantity: int
    remaining_days: int
    return_discount_rate: float
    shipping_borne_by: str
    estimated_refund: float
    shipping_cost: float
    net_recovery: float


@dataclass
class DisposalOption:
    action: str
    feasible: bool
    estimated_value: float
    estimated_cost: float
    net_benefit: float
    reason: str


@dataclass
class DisposalItem:
    record: InventoryRecord
    tier: str
    action: str
    transfer: Optional[TransferSuggestion] = None
    discount_rate: Optional[float] = None
    return_app: Optional[ReturnApplication] = None
    selection_reason: str = ""
    all_options: List[DisposalOption] = field(default_factory=list)


@dataclass
class ExecutionLog:
    timestamp: str
    input_dir: str
    output_dir: str
    confirm: bool
    thresholds: Dict[str, int]
    total_records: int
    dirty_records: int
    clean_records: int
    disposal_summary: Dict
    work_order_count: int = 0
    return_summary: Dict = field(default_factory=dict)


def load_supplier_rules(input_dir: str) -> Dict[str, SupplierReturnRule]:
    rules = {}
    rule_file = os.path.join(input_dir, "supplier-rules.csv")
    if not os.path.exists(rule_file):
        default_rules = {
            "嘉兴粽子厂": SupplierReturnRule(
                supplier="嘉兴粽子厂",
                min_remaining_days_ratio=0.4,
                return_discount_rate=0.8,
                shipping_borne_by="supplier",
                max_return_ratio=1.0,
                allowed_products=["鲜肉粽子(礼盒)", "鲜肉粽子(散装)", "豆沙粽子(礼盒)", "蜜枣粽子(礼盒)"]
            ),
            "高邮鸭蛋厂": SupplierReturnRule(
                supplier="高邮鸭蛋厂",
                min_remaining_days_ratio=0.5,
                return_discount_rate=0.85,
                shipping_borne_by="split",
                max_return_ratio=0.8,
                allowed_products=["咸鸭蛋(礼盒)", "咸鸭蛋(散装)"]
            ),
            "湖北糕点厂": SupplierReturnRule(
                supplier="湖北糕点厂",
                min_remaining_days_ratio=0.3,
                return_discount_rate=0.75,
                shipping_borne_by="buyer",
                max_return_ratio=0.6,
                allowed_products=["绿豆糕", "艾草糕"]
            ),
            "绍兴酒厂": SupplierReturnRule(
                supplier="绍兴酒厂",
                min_remaining_days_ratio=0.6,
                return_discount_rate=0.9,
                shipping_borne_by="supplier",
                max_return_ratio=1.0,
                allowed_products=["雄黄酒"]
            ),
        }
        return default_rules

    try:
        with open(rule_file, "r", encoding="utf-8-sig") as f:
            reader = csv.DictReader(f)
            for row in reader:
                supplier = row["供应商"].strip()
                rules[supplier] = SupplierReturnRule(
                    supplier=supplier,
                    min_remaining_days_ratio=float(row["最低剩余保质期比例"]),
                    return_discount_rate=float(row["退货折扣率"]),
                    shipping_borne_by=row["运费承担方"].strip(),
                    max_return_ratio=float(row["最大退货比例"]),
                    allowed_products=[p.strip() for p in row["可退商品"].split(";") if p.strip()],
                )
    except Exception as e:
        print(f"[警告] 读取供应商规则失败，使用默认规则: {e}")
        return load_supplier_rules("__nonexistent__")
    return rules


def get_supplier_for_product(product: str, rules: Dict[str, SupplierReturnRule]) -> str:
    for supplier, rule in rules.items():
        if product in rule.allowed_products:
            return supplier
    return "默认供应商"


def parse_args():
    parser = argparse.ArgumentParser(
        description="临期食品库存自动化处置系统 - 扫描库存台账，生成临期处置预案和工单"
    )
    parser.add_argument(
        "--input-dir",
        "-i",
        default="./examples",
        help="库存台账目录 (默认: ./examples)",
    )
    parser.add_argument(
        "--output-dir",
        "-o",
        default="./output",
        help="输出目录 (默认: ./output)",
    )
    parser.add_argument(
        "--confirm",
        action="store_true",
        help="确认处置方案，生成正式工单（默认仅生成预案）",
    )
    parser.add_argument(
        "--thresholds",
        default="7,30,60",
        help="临期分档阈值（天），格式: 紧急,高度,中度 (默认: 7,30,60)",
    )
    parser.add_argument(
        "--out-of-stock-threshold",
        type=int,
        default=20,
        help="缺货判定阈值，低于此数量视为缺货 (默认: 20)",
    )
    parser.add_argument(
        "--current-date",
        help="指定当前日期（用于测试），格式: YYYY-MM-DD (默认: 系统当前日期)",
    )
    parser.add_argument(
        "--shipping-cost-per-unit",
        type=float,
        default=2.0,
        help="单件商品退货运费估算 (默认: 2.0元)",
    )
    return parser.parse_args()


def parse_thresholds(threshold_str: str) -> Dict[str, int]:
    parts = [int(x.strip()) for x in threshold_str.split(",")]
    if len(parts) != 3:
        raise ValueError("阈值必须包含3个值: 紧急,高度,中度")
    t_emergency, t_high, t_mid = sorted(parts)
    return {
        "emergency": t_emergency,
        "high": t_high,
        "mid": t_mid,
    }


def read_csv_files(input_dir: str) -> List[Dict]:
    records = []
    csv_files = glob.glob(os.path.join(input_dir, "*.csv"))
    csv_files = [f for f in csv_files if not f.endswith("supplier-rules.csv")]
    for csv_file in sorted(csv_files):
        filename = os.path.basename(csv_file)
        try:
            with open(csv_file, "r", encoding="utf-8-sig") as f:
                reader = csv.DictReader(f)
                for row in reader:
                    row["_source_file"] = filename
                    records.append(row)
        except Exception as e:
            print(f"[警告] 无法读取文件 {filename}: {e}")
    return records


def validate_record(
    row: Dict, current_date: datetime, seen_batches: set, supplier_rules: Dict[str, SupplierReturnRule]
) -> Tuple[Optional[InventoryRecord], Optional[DirtyRecord]]:
    errors = []
    raw_data = {k: v for k, v in row.items() if not k.startswith("_")}
    source_file = row.get("_source_file", "unknown")

    required_fields = ["商品", "批次", "生产日期", "保质期天数", "所在仓或门店", "库存数量"]
    for field in required_fields:
        if field not in row or not str(row[field]).strip():
            errors.append(f"缺少字段或为空: {field}")

    if errors:
        return None, DirtyRecord(raw_data=raw_data, source_file=source_file, errors=errors)

    batch = str(row["批次"]).strip()
    if batch in seen_batches:
        errors.append(f"批次号重复: {batch}")
    else:
        seen_batches.add(batch)

    try:
        prod_date = datetime.strptime(str(row["生产日期"]).strip(), "%Y-%m-%d")
    except ValueError:
        errors.append(f"生产日期格式错误: {row['生产日期']}，应为 YYYY-MM-DD")
        prod_date = None

    try:
        shelf_life = int(str(row["保质期天数"]).strip())
        if shelf_life <= 0:
            errors.append(f"保质期天数无效: {shelf_life}，应为正整数")
    except ValueError:
        errors.append(f"保质期天数字段非数字: {row['保质期天数']}")
        shelf_life = None

    try:
        quantity = int(str(row["库存数量"]).strip())
        if quantity < 0:
            errors.append(f"库存数量为负: {quantity}")
        if quantity > 100000:
            errors.append(f"库存数量异常过大: {quantity}，疑似脏数据")
    except ValueError:
        errors.append(f"库存数量字段非数字: {row['库存数量']}")
        quantity = None

    if prod_date and prod_date > current_date:
        errors.append(f"生产日期晚于当前日期: {prod_date.strftime('%Y-%m-%d')}")

    supplier = str(row.get("供应商", "")).strip()
    if not supplier:
        product = str(row["商品"]).strip()
        supplier = get_supplier_for_product(product, supplier_rules)

    is_sealed = True
    if "是否未开封" in row and str(row["是否未开封"]).strip():
        sealed_val = str(row["是否未开封"]).strip().lower()
        is_sealed = sealed_val in ["是", "true", "1", "yes", "未开封"]

    unit_cost = 0.0
    if "单位成本" in row and str(row["单位成本"]).strip():
        try:
            unit_cost = float(str(row["单位成本"]).strip())
        except ValueError:
            pass
    if unit_cost <= 0:
        product = str(row["商品"]).strip()
        cost_map = {
            "鲜肉粽子(礼盒)": 68.0,
            "鲜肉粽子(散装)": 32.0,
            "豆沙粽子(礼盒)": 58.0,
            "蜜枣粽子(礼盒)": 62.0,
            "咸鸭蛋(礼盒)": 45.0,
            "咸鸭蛋(散装)": 28.0,
            "绿豆糕": 25.0,
            "艾草糕": 22.0,
            "雄黄酒": 88.0,
        }
        unit_cost = cost_map.get(product, 30.0)

    if errors:
        return None, DirtyRecord(raw_data=raw_data, source_file=source_file, errors=errors)

    record = InventoryRecord(
        product=str(row["商品"]).strip(),
        batch=batch,
        production_date=prod_date,
        shelf_life_days=shelf_life,
        location=str(row["所在仓或门店"]).strip(),
        quantity=quantity,
        source_file=source_file,
        supplier=supplier,
        is_sealed=is_sealed,
        unit_cost=unit_cost,
    )
    record.remaining_days = (record.expiry_date - current_date).days
    return record, None


def classify_tier(remaining_days: int, thresholds: Dict[str, int]) -> str:
    if remaining_days <= 0:
        return "expired"
    elif remaining_days <= thresholds["emergency"]:
        return "emergency"
    elif remaining_days <= thresholds["high"]:
        return "high"
    elif remaining_days <= thresholds["mid"]:
        return "mid"
    else:
        return "normal"


def get_tier_label(tier: str) -> str:
    labels = {
        "expired": "已过期",
        "emergency": "紧急临期",
        "high": "高度临期",
        "mid": "中度临期",
        "normal": "正常库存",
    }
    return labels.get(tier, tier)


def analyze_stock_by_location(records: List[InventoryRecord]) -> Dict[str, Dict[str, int]]:
    location_stock = defaultdict(lambda: defaultdict(int))
    for rec in records:
        location_stock[rec.location][rec.product] += rec.quantity
    return location_stock


def find_out_of_stock_locations(
    location_stock: Dict[str, Dict[str, int]],
    all_products: List[str],
    threshold: int,
) -> Dict[str, List[str]]:
    oos_locations = defaultdict(list)
    all_locations = list(location_stock.keys())
    for location in all_locations:
        for product in all_products:
            stock = location_stock[location].get(product, 0)
            if stock < threshold:
                oos_locations[location].append(product)
    return oos_locations


def find_overstock_locations(
    location_stock: Dict[str, Dict[str, int]],
    all_products: List[str],
    threshold: int,
) -> Dict[str, List[str]]:
    overstock = defaultdict(list)
    avg_stock = {}
    for product in all_products:
        total = sum(location_stock[loc].get(product, 0) for loc in location_stock)
        avg = total / max(len(location_stock), 1)
        avg_stock[product] = avg

    for location, products in location_stock.items():
        for product in all_products:
            stock = products.get(product, 0)
            if stock >= threshold and stock > avg_stock[product] * 1.5:
                overstock[location].append(product)
    return overstock


def generate_transfer_suggestions(
    records: List[InventoryRecord],
    location_stock: Dict[str, Dict[str, int]],
    out_of_stock_threshold: int,
    thresholds: Dict[str, int],
) -> List[TransferSuggestion]:
    suggestions = []
    all_products = list(set(r.product for r in records))
    all_locations = list(location_stock.keys())

    oos = find_out_of_stock_locations(location_stock, all_products, out_of_stock_threshold)

    product_needs = defaultdict(lambda: defaultdict(int))
    for location, products in oos.items():
        for product in products:
            current = location_stock[location].get(product, 0)
            need = out_of_stock_threshold - current
            product_needs[product][location] = need

    for product, needs in product_needs.items():
        if not needs:
            continue

        candidates = []
        for rec in records:
            if rec.product != product:
                continue
            tier = classify_tier(rec.remaining_days, thresholds)
            if tier in ["mid", "high"]:
                candidates.append(rec)

        candidates.sort(key=lambda r: r.remaining_days)

        for rec in candidates:
            if rec.quantity <= 0:
                continue
            for oos_location, need in list(needs.items()):
                if need <= 0 or rec.quantity <= 0:
                    continue
                if oos_location == rec.location:
                    continue
                transfer_qty = min(rec.quantity, need)
                transfer_value = transfer_qty * rec.unit_cost * 0.9
                suggestions.append(
                    TransferSuggestion(
                        product=product,
                        batch=rec.batch,
                        from_location=rec.location,
                        to_location=oos_location,
                        quantity=transfer_qty,
                        remaining_days=rec.remaining_days,
                        estimated_value=transfer_value,
                    )
                )
                rec.quantity -= transfer_qty
                needs[oos_location] -= transfer_qty
                location_stock[rec.location][product] -= transfer_qty
                location_stock[oos_location][product] += transfer_qty

    return suggestions


def evaluate_return_option(
    rec: InventoryRecord,
    supplier_rules: Dict[str, SupplierReturnRule],
    shipping_cost_per_unit: float,
) -> DisposalOption:
    if not rec.is_sealed:
        return DisposalOption(
            action="退货",
            feasible=False,
            estimated_value=0,
            estimated_cost=0,
            net_benefit=0,
            reason="商品已开封，不符合退货条件"
        )

    rule = supplier_rules.get(rec.supplier)
    if not rule:
        return DisposalOption(
            action="退货",
            feasible=False,
            estimated_value=0,
            estimated_cost=0,
            net_benefit=0,
            reason=f"供应商{rec.supplier}无退货规则"
        )

    if rule.allowed_products and rec.product not in rule.allowed_products:
        return DisposalOption(
            action="退货",
            feasible=False,
            estimated_value=0,
            estimated_cost=0,
            net_benefit=0,
            reason=f"商品{rec.product}不在供应商{rec.supplier}可退清单内"
        )

    remaining_ratio = rec.remaining_days / max(rec.shelf_life_days, 1)
    if remaining_ratio < rule.min_remaining_days_ratio:
        return DisposalOption(
            action="退货",
            feasible=False,
            estimated_value=0,
            estimated_cost=0,
            net_benefit=0,
            reason=f"剩余保质期比例{remaining_ratio:.1%}低于供应商要求的{rule.min_remaining_days_ratio:.1%}"
        )

    if rec.tier == "expired":
        return DisposalOption(
            action="退货",
            feasible=False,
            estimated_value=0,
            estimated_cost=0,
            net_benefit=0,
            reason="商品已过期，无法退货"
        )

    returnable_qty = int(rec.quantity * rule.max_return_ratio)
    if returnable_qty <= 0:
        return DisposalOption(
            action="退货",
            feasible=False,
            estimated_value=0,
            estimated_cost=0,
            net_benefit=0,
            reason=f"按最大退货比例{rule.max_return_ratio:.0%}计算无可退数量"
        )

    total_cost = rec.unit_cost * returnable_qty
    refund = total_cost * rule.return_discount_rate

    shipping_total = shipping_cost_per_unit * returnable_qty
    if rule.shipping_borne_by == "supplier":
        our_shipping_cost = 0
        shipping_note = "供应商承担"
    elif rule.shipping_borne_by == "split":
        our_shipping_cost = shipping_total * 0.5
        shipping_note = "双方各承担50%"
    else:
        our_shipping_cost = shipping_total
        shipping_note = "我方承担"

    net_recovery = refund - our_shipping_cost

    return DisposalOption(
        action="退货",
        feasible=True,
        estimated_value=refund,
        estimated_cost=our_shipping_cost,
        net_benefit=net_recovery,
        reason=f"可退{returnable_qty}件，退款{refund:.2f}元（折扣{rule.return_discount_rate:.0%}），运费{shipping_note}，净回收{net_recovery:.2f}元"
    )


def create_return_application(
    rec: InventoryRecord,
    supplier_rules: Dict[str, SupplierReturnRule],
    shipping_cost_per_unit: float,
    quantity: Optional[int] = None,
) -> Optional[ReturnApplication]:
    rule = supplier_rules.get(rec.supplier)
    if not rule:
        return None

    if quantity is None:
        quantity = int(rec.quantity * rule.max_return_ratio)

    shipping_total = shipping_cost_per_unit * quantity
    if rule.shipping_borne_by == "supplier":
        our_shipping_cost = 0
    elif rule.shipping_borne_by == "split":
        our_shipping_cost = shipping_total * 0.5
    else:
        our_shipping_cost = shipping_total

    refund = rec.unit_cost * quantity * rule.return_discount_rate
    net_recovery = refund - our_shipping_cost

    return ReturnApplication(
        product=rec.product,
        batch=rec.batch,
        supplier=rec.supplier,
        location=rec.location,
        quantity=quantity,
        remaining_days=rec.remaining_days,
        return_discount_rate=rule.return_discount_rate,
        shipping_borne_by=rule.shipping_borne_by,
        estimated_refund=refund,
        shipping_cost=our_shipping_cost,
        net_recovery=net_recovery,
    )


def evaluate_transfer_option(
    rec: InventoryRecord,
    transfers_for_batch: List[TransferSuggestion],
) -> DisposalOption:
    if not transfers_for_batch:
        return DisposalOption(
            action="调拨",
            feasible=False,
            estimated_value=0,
            estimated_cost=0,
            net_benefit=0,
            reason="无缺货门店需求，暂不建议调拨"
        )

    total_value = sum(t.estimated_value for t in transfers_for_batch)
    total_qty = sum(t.quantity for t in transfers_for_batch)
    transfer_cost = total_qty * 1.0

    return DisposalOption(
        action="调拨",
        feasible=True,
        estimated_value=total_value,
        estimated_cost=transfer_cost,
        net_benefit=total_value - transfer_cost,
        reason=f"可调拨{total_qty}件至缺货门店，预估保值{total_value:.2f}元，调拨成本{transfer_cost:.2f}元，净收益{total_value - transfer_cost:.2f}元"
    )


def evaluate_discount_option(rec: InventoryRecord, tier: str) -> DisposalOption:
    if tier == "expired":
        return DisposalOption(
            action="降价",
            feasible=False,
            estimated_value=0,
            estimated_cost=0,
            net_benefit=0,
            reason="已过期商品无法降价销售"
        )

    if tier == "emergency":
        discount_rate = 0.5
        discount_label = "5折"
    elif tier == "high":
        discount_rate = 0.7
        discount_label = "7折"
    else:
        discount_rate = 0.85
        discount_label = "8.5折"

    revenue = rec.unit_cost * rec.quantity * discount_rate * 1.2
    disposal_cost = rec.quantity * 0.5

    return DisposalOption(
        action="降价",
        feasible=True,
        estimated_value=revenue,
        estimated_cost=disposal_cost,
        net_benefit=revenue - disposal_cost,
        reason=f"{discount_label}促销，预估收入{revenue:.2f}元（成本{rec.unit_cost:.2f}元/件×{rec.quantity}件×{discount_rate}×加成1.2），处理成本{disposal_cost:.2f}元"
    )


def evaluate_loss_option(rec: InventoryRecord) -> DisposalOption:
    total_cost = rec.unit_cost * rec.quantity
    disposal_fee = rec.quantity * 3.0

    return DisposalOption(
        action="报损",
        feasible=True,
        estimated_value=0,
        estimated_cost=total_cost + disposal_fee,
        net_benefit=-(total_cost + disposal_fee),
        reason=f"需销毁{rec.quantity}件，损失成本{total_cost:.2f}元+处理费{disposal_fee:.2f}元，合计损失{total_cost + disposal_fee:.2f}元"
    )


def select_best_option(options: List[DisposalOption]) -> Tuple[DisposalOption, str]:
    feasible_options = [o for o in options if o.feasible]
    if not feasible_options:
        loss_opt = [o for o in options if o.action == "报损"][0]
        return loss_opt, "无可行处置方式，只能报损处理"

    feasible_options.sort(key=lambda o: o.net_benefit, reverse=True)
    best = feasible_options[0]

    if best.action == "退货":
        reason = f"退货净回收最高（{best.net_benefit:.2f}元），"
    elif best.action == "调拨":
        reason = f"调拨净收益最高（{best.net_benefit:.2f}元），"
    elif best.action == "降价":
        reason = f"降价促销净收益最高（{best.net_benefit:.2f}元），"
    else:
        reason = "只能报损，"

    comparisons = []
    for o in feasible_options[1:]:
        diff = best.net_benefit - o.net_benefit
        comparisons.append(f"比{o.action}多收益{diff:.2f}元")
    if comparisons:
        reason += "，".join(comparisons)
    else:
        reason += "为唯一可行方案"

    return best, reason


def generate_disposal_items(
    records: List[InventoryRecord],
    transfers: List[TransferSuggestion],
    thresholds: Dict[str, int],
    supplier_rules: Dict[str, SupplierReturnRule],
    shipping_cost_per_unit: float,
) -> List[DisposalItem]:
    items = []
    transfer_map = defaultdict(list)
    for t in transfers:
        transfer_map[t.batch].append(t)

    for rec in records:
        tier = classify_tier(rec.remaining_days, thresholds)
        if tier == "normal":
            continue

        batch_transfers = transfer_map.get(rec.batch, [])
        original_qty = rec.quantity + sum(t.quantity for t in batch_transfers)

        temp_rec = InventoryRecord(
            product=rec.product,
            batch=rec.batch,
            production_date=rec.production_date,
            shelf_life_days=rec.shelf_life_days,
            location=rec.location,
            quantity=original_qty,
            source_file=rec.source_file,
            supplier=rec.supplier,
            is_sealed=rec.is_sealed,
            unit_cost=rec.unit_cost,
            remaining_days=rec.remaining_days,
            expiry_date=rec.expiry_date,
        )
        temp_rec.tier = tier

        return_opt = evaluate_return_option(temp_rec, supplier_rules, shipping_cost_per_unit)
        transfer_opt = evaluate_transfer_option(temp_rec, batch_transfers)
        discount_opt = evaluate_discount_option(temp_rec, tier)
        loss_opt = evaluate_loss_option(temp_rec)

        all_options = [return_opt, transfer_opt, discount_opt, loss_opt]

        best_option, selection_reason = select_best_option(all_options)

        discount_rate = None
        return_app = None
        selected_transfers = []

        if best_option.action == "退货":
            rule = supplier_rules.get(rec.supplier)
            if rule:
                returnable_qty = int(original_qty * rule.max_return_ratio)
                return_app = create_return_application(temp_rec, supplier_rules, shipping_cost_per_unit, returnable_qty)
                remaining_qty = original_qty - returnable_qty
                if remaining_qty > 0:
                    leftover_rec = InventoryRecord(
                        product=rec.product,
                        batch=rec.batch,
                        production_date=rec.production_date,
                        shelf_life_days=rec.shelf_life_days,
                        location=rec.location,
                        quantity=remaining_qty,
                        source_file=rec.source_file,
                        supplier=rec.supplier,
                        is_sealed=rec.is_sealed,
                        unit_cost=rec.unit_cost,
                        remaining_days=rec.remaining_days,
                        expiry_date=rec.expiry_date,
                    )
                    leftover_rec.tier = tier
                    leftover_discount_opt = evaluate_discount_option(leftover_rec, tier)
                    if leftover_discount_opt.feasible and tier == "emergency":
                        discount_rate = 0.5
                    elif leftover_discount_opt.feasible:
                        discount_rate = 0.7
                    items.append(
                        DisposalItem(
                            record=leftover_rec,
                            tier=tier,
                            action="降价促销",
                            discount_rate=discount_rate,
                            selection_reason=f"退货后剩余{remaining_qty}件，改为降价促销",
                            all_options=[leftover_discount_opt, evaluate_loss_option(leftover_rec)],
                        )
                    )
                temp_rec.quantity = returnable_qty
        elif best_option.action == "调拨":
            selected_transfers = batch_transfers
            if rec.quantity > 0:
                leftover_rec = InventoryRecord(
                    product=rec.product,
                    batch=rec.batch,
                    production_date=rec.production_date,
                    shelf_life_days=rec.shelf_life_days,
                    location=rec.location,
                    quantity=rec.quantity,
                    source_file=rec.source_file,
                    supplier=rec.supplier,
                    is_sealed=rec.is_sealed,
                    unit_cost=rec.unit_cost,
                    remaining_days=rec.remaining_days,
                    expiry_date=rec.expiry_date,
                )
                leftover_rec.tier = tier
                if tier == "emergency":
                    discount_rate = 0.5
                    action = "紧急降价促销"
                else:
                    discount_rate = 0.7
                    action = "降价促销"
                items.append(
                    DisposalItem(
                        record=leftover_rec,
                        tier=tier,
                        action=action,
                        discount_rate=discount_rate,
                        selection_reason=f"调拨后剩余{rec.quantity}件，{action}",
                        all_options=[evaluate_discount_option(leftover_rec, tier), evaluate_loss_option(leftover_rec)],
                    )
                )
        elif best_option.action == "降价":
            if tier == "emergency":
                discount_rate = 0.5
            elif tier == "high":
                discount_rate = 0.7
            else:
                discount_rate = 0.85

        action_label = {
            "退货": "供应商退货",
            "调拨": "跨店调拨",
            "降价": "紧急降价促销" if tier == "emergency" else "降价促销",
            "报损": "报废",
        }.get(best_option.action, best_option.action)

        if selected_transfers:
            for t in selected_transfers:
                transfer_rec = InventoryRecord(
                    product=rec.product,
                    batch=rec.batch,
                    production_date=rec.production_date,
                    shelf_life_days=rec.shelf_life_days,
                    location=rec.location,
                    quantity=t.quantity,
                    source_file=rec.source_file,
                    supplier=rec.supplier,
                    is_sealed=rec.is_sealed,
                    unit_cost=rec.unit_cost,
                    remaining_days=rec.remaining_days,
                    expiry_date=rec.expiry_date,
                )
                items.append(
                    DisposalItem(
                        record=transfer_rec,
                        tier=tier,
                        action="跨店调拨",
                        transfer=t,
                        selection_reason=selection_reason,
                        all_options=all_options,
                    )
                )
        else:
            if best_option.action == "退货" and return_app:
                items.append(
                    DisposalItem(
                        record=temp_rec,
                        tier=tier,
                        action="供应商退货",
                        return_app=return_app,
                        selection_reason=selection_reason,
                        all_options=all_options,
                    )
                )
            elif best_option.action != "调拨" or (best_option.action == "调拨" and not selected_transfers):
                items.append(
                    DisposalItem(
                        record=temp_rec if best_option.action == "退货" else rec,
                        tier=tier,
                        action=action_label,
                        discount_rate=discount_rate,
                        selection_reason=selection_reason,
                        all_options=all_options,
                    )
                )

    return items


def write_dirty_records(dirty_records: List[DirtyRecord], output_dir: str):
    filepath = os.path.join(output_dir, "脏数据记录.csv")
    with open(filepath, "w", encoding="utf-8-sig", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(["来源文件", "商品", "批次", "生产日期", "保质期天数", "所在仓或门店", "库存数量", "错误原因"])
        for dr in dirty_records:
            writer.writerow([
                dr.source_file,
                dr.raw_data.get("商品", ""),
                dr.raw_data.get("批次", ""),
                dr.raw_data.get("生产日期", ""),
                dr.raw_data.get("保质期天数", ""),
                dr.raw_data.get("所在仓或门店", ""),
                dr.raw_data.get("库存数量", ""),
                "; ".join(dr.errors),
            ])
    return filepath


def format_options_comparison(options: List[DisposalOption]) -> str:
    parts = []
    for opt in options:
        status = "可行" if opt.feasible else "不可行"
        parts.append(f"[{opt.action}] {status}（净收益{opt.net_benefit:.2f}元）: {opt.reason}")
    return " | ".join(parts)


def write_disposal_plan(
    disposal_items: List[DisposalItem],
    thresholds: Dict[str, int],
    output_dir: str,
    current_date: str,
):
    filepath = os.path.join(output_dir, f"临期处置预案_{current_date}.csv")
    with open(filepath, "w", encoding="utf-8-sig", newline="") as f:
        writer = csv.writer(f)
        writer.writerow([
            "临期档位", "商品", "批次", "生产日期", "到期日期", "剩余天数",
            "所在仓或门店", "库存数量", "供应商", "是否未开封", "处置建议",
            "折扣率", "调出门店", "调入门店", "调拨数量",
            "退货供应商", "退货折扣", "运费承担", "预估退款", "预估运费", "净回收金额",
            "选择理由", "各方式对比"
        ])
        tier_order = ["expired", "emergency", "high", "mid"]
        tier_label = {
            "expired": f"已过期(≤0天)",
            "emergency": f"紧急临期(≤{thresholds['emergency']}天)",
            "high": f"高度临期(≤{thresholds['high']}天)",
            "mid": f"中度临期(≤{thresholds['mid']}天)",
        }
        for tier in tier_order:
            tier_items = [item for item in disposal_items if item.tier == tier]
            for item in sorted(tier_items, key=lambda x: x.record.remaining_days):
                rec = item.record
                transfer = item.transfer
                ret = item.return_app
                writer.writerow([
                    tier_label[tier],
                    rec.product,
                    rec.batch,
                    rec.production_date.strftime("%Y-%m-%d"),
                    rec.expiry_date.strftime("%Y-%m-%d"),
                    rec.remaining_days,
                    rec.location,
                    rec.quantity,
                    rec.supplier,
                    "是" if rec.is_sealed else "否",
                    item.action,
                    f"{int(item.discount_rate*10)}折" if item.discount_rate else "",
                    transfer.from_location if transfer else "",
                    transfer.to_location if transfer else "",
                    transfer.quantity if transfer else "",
                    ret.supplier if ret else "",
                    f"{int(ret.return_discount_rate*100)}%" if ret else "",
                    {"supplier": "供应商", "buyer": "买方", "split": "双方分摊"}.get(ret.shipping_borne_by, "") if ret else "",
                    f"{ret.estimated_refund:.2f}" if ret else "",
                    f"{ret.shipping_cost:.2f}" if ret else "",
                    f"{ret.net_recovery:.2f}" if ret else "",
                    item.selection_reason,
                    format_options_comparison(item.all_options),
                ])
    return filepath


def write_summary(
    disposal_items: List[DisposalItem],
    dirty_records: List[DirtyRecord],
    thresholds: Dict[str, int],
    output_dir: str,
    current_date: str,
    confirm: bool,
):
    filepath = os.path.join(output_dir, f"处置汇总_{current_date}.md")
    tier_stats = defaultdict(lambda: {"count": 0, "quantity": 0})
    action_stats = defaultdict(lambda: {"count": 0, "quantity": 0})
    transfer_stats = {"count": 0, "quantity": 0}
    return_stats = defaultdict(lambda: {"count": 0, "quantity": 0, "refund": 0.0, "shipping": 0.0, "net": 0.0})
    return_items = []

    for item in disposal_items:
        tier_stats[item.tier]["count"] += 1
        tier_stats[item.tier]["quantity"] += item.record.quantity
        action_stats[item.action]["count"] += 1
        action_stats[item.action]["quantity"] += item.record.quantity
        if item.transfer:
            transfer_stats["count"] += 1
            transfer_stats["quantity"] += item.transfer.quantity
        if item.return_app:
            ret = item.return_app
            return_stats[ret.supplier]["count"] += 1
            return_stats[ret.supplier]["quantity"] += ret.quantity
            return_stats[ret.supplier]["refund"] += ret.estimated_refund
            return_stats[ret.supplier]["shipping"] += ret.shipping_cost
            return_stats[ret.supplier]["net"] += ret.net_recovery
            return_items.append(item)

    with open(filepath, "w", encoding="utf-8") as f:
        f.write(f"# 临期食品处置汇总报告\n\n")
        f.write(f"**生成日期**: {current_date}\n\n")
        f.write(f"**状态**: {'正式处置工单' if confirm else '预案待确认'}\n\n")

        f.write(f"## 一、数据概览\n\n")
        f.write(f"- 脏数据记录: {len(dirty_records)} 条（详见《脏数据记录.csv》）\n")
        f.write(f"- 临期批次总数: {len(disposal_items)} 条\n")
        f.write(f"- 临期商品总数量: {sum(item.record.quantity for item in disposal_items)} 件\n\n")

        f.write(f"## 二、临期分档统计\n\n")
        f.write(f"| 临期档位 | 阈值 | 批次数 | 商品数量 |\n")
        f.write(f"|---------|------|--------|----------|\n")
        for tier in ["expired", "emergency", "high", "mid"]:
            label = get_tier_label(tier)
            if tier == "expired":
                threshold = "≤0天"
            else:
                threshold = f"≤{thresholds[tier]}天"
            stats = tier_stats[tier]
            f.write(f"| {label} | {threshold} | {stats['count']} | {stats['quantity']} |\n")
        f.write("\n")

        f.write(f"## 三、处置建议统计\n\n")
        f.write(f"| 处置方式 | 批次数 | 商品数量 |\n")
        f.write(f"|---------|--------|----------|\n")
        for action, stats in sorted(action_stats.items()):
            f.write(f"| {action} | {stats['count']} | {stats['quantity']} |\n")
        f.write("\n")

        if return_stats:
            f.write(f"## 四、供应商退货汇总\n\n")
            f.write(f"| 供应商 | 退货批次数 | 退货数量 | 预估退款(元) | 我方承担运费(元) | 净回收金额(元) |\n")
            f.write(f"|--------|-----------|---------|-------------|----------------|--------------|\n")
            total_return_qty = 0
            total_refund = 0.0
            total_shipping = 0.0
            total_net = 0.0
            for supplier, stats in sorted(return_stats.items()):
                f.write(f"| {supplier} | {stats['count']} | {stats['quantity']} | {stats['refund']:.2f} | {stats['shipping']:.2f} | {stats['net']:.2f} |\n")
                total_return_qty += stats["quantity"]
                total_refund += stats["refund"]
                total_shipping += stats["shipping"]
                total_net += stats["net"]
            f.write(f"| **合计** | **{sum(s['count'] for s in return_stats.values())}** | **{total_return_qty}** | **{total_refund:.2f}** | **{total_shipping:.2f}** | **{total_net:.2f}** |\n")
            f.write("\n")

        if transfer_stats["count"] > 0:
            section_num = "五" if return_stats else "四"
            f.write(f"## {section_num}、调拨明细\n\n")
            f.write(f"共生成 {transfer_stats['count']} 条调拨建议，涉及 {transfer_stats['quantity']} 件商品：\n\n")
            f.write("| 商品 | 调出 | 调入 | 数量 | 剩余天数 |\n")
            f.write("|------|------|------|------|----------|\n")
            for item in disposal_items:
                if item.transfer:
                    t = item.transfer
                    f.write(f"| {t.product} | {t.from_location} | {t.to_location} | {t.quantity} | {t.remaining_days} |\n")
            f.write("\n")

        f.write(f"## {'六' if return_stats and transfer_stats['count'] > 0 else ('五' if (return_stats or transfer_stats['count'] > 0) else '四')}、处置决策理由说明\n\n")
        f.write(f"### 四种处置方式优先级比较逻辑：\n\n")
        f.write(f"1. **供应商退货**：未开封商品在满足供应商退货规则时，计算退款-运费后的净回收金额\n")
        f.write(f"2. **跨店调拨**：有缺货门店需求时，计算保值金额-调拨成本后的净收益\n")
        f.write(f"3. **降价促销**：按临期等级计算折扣销售收入-处理成本后的净收益\n")
        f.write(f"4. **报废报损**：无可行方案时，损失全部成本+处理费用\n\n")
        f.write(f"系统自动选择净收益/净回收最高的处置方式。\n\n")

        f.write(f"### 各批次选择理由：\n\n")
        f.write("| 商品 | 批次 | 处置方式 | 选择理由 |\n")
        f.write("|------|------|---------|---------|\n")
        for item in sorted(disposal_items, key=lambda x: x.record.remaining_days):
            f.write(f"| {item.record.product} | {item.record.batch} | {item.action} | {item.selection_reason} |\n")
        f.write("\n")

        next_section_num = "七" if return_stats and transfer_stats["count"] > 0 else ("六" if (return_stats or transfer_stats["count"] > 0) else "五")
        f.write(f"## {next_section_num}、下一步操作\n\n")
        if not confirm:
            f.write(f"请审核本预案及《临期处置预案_{current_date}.csv》，确认无误后执行：\n\n")
            f.write(f"```bash\n")
            f.write(f"python3 stockclear.py --confirm --input-dir ./examples --output-dir ./output\n")
            f.write(f"```\n")
        else:
            f.write(f"本预案已确认，正式工单已生成。请按《正式处置工单_{current_date}.csv》执行。\n")
            f.write(f"退货相关汇总详见《供应商退货汇总_{current_date}.csv》，异常情况详见《处置异常清单_{current_date}.csv》。\n")

    return filepath


def write_work_order(
    disposal_items: List[DisposalItem],
    output_dir: str,
    current_date: str,
):
    filepath = os.path.join(output_dir, f"正式处置工单_{current_date}.csv")
    with open(filepath, "w", encoding="utf-8-sig", newline="") as f:
        writer = csv.writer(f)
        writer.writerow([
            "工单号", "处置类型", "商品", "批次", "所在仓或门店",
            "目标仓或门店/供应商", "数量", "截止日期", "折扣率/退货折扣",
            "预估金额", "选择理由", "执行人", "执行状态"
        ])
        order_num = 1
        for item in sorted(disposal_items, key=lambda x: x.record.remaining_days):
            rec = item.record
            prefix = "WO"
            target = ""
            rate = ""
            estimated = ""

            if item.tier == "expired":
                prefix = "SC"
            elif item.return_app:
                prefix = "RT"
                target = item.return_app.supplier
                rate = f"{int(item.return_app.return_discount_rate*100)}%"
                estimated = f"净回收{item.return_app.net_recovery:.2f}元"
            elif item.transfer:
                prefix = "TR"
                target = item.transfer.to_location
                estimated = f"调拨{item.transfer.quantity}件"
            elif "降价" in item.action:
                prefix = "DS"
                rate = f"{int(item.discount_rate*10)}折" if item.discount_rate else ""
                if item.discount_rate:
                    total_est = rec.quantity * rec.unit_cost * item.discount_rate * 1.2
                    estimated = f"预估收入{total_est:.2f}元"

            order_id = f"{prefix}-{current_date.replace('-', '')}-{order_num:04d}"
            deadline = rec.expiry_date.strftime("%Y-%m-%d")

            writer.writerow([
                order_id,
                item.action,
                rec.product,
                rec.batch,
                rec.location,
                target,
                rec.quantity,
                deadline,
                rate,
                estimated,
                item.selection_reason,
                "",
                "待执行",
            ])
            order_num += 1
    return filepath


def write_supplier_return_summary(
    disposal_items: List[DisposalItem],
    output_dir: str,
    current_date: str,
):
    filepath = os.path.join(output_dir, f"供应商退货汇总_{current_date}.csv")
    return_items = [item for item in disposal_items if item.return_app]

    with open(filepath, "w", encoding="utf-8-sig", newline="") as f:
        writer = csv.writer(f)
        writer.writerow([
            "申请单号", "供应商", "商品", "批次", "所在仓或门店",
            "退货数量", "剩余保质期天数", "退货折扣率",
            "预估退款金额", "我方承担运费", "净回收金额",
            "运费承担方式", "选择理由"
        ])
        req_num = 1
        supplier_totals = defaultdict(lambda: {"qty": 0, "refund": 0.0, "shipping": 0.0, "net": 0.0})

        for item in sorted(return_items, key=lambda x: (x.return_app.supplier, x.record.remaining_days)):
            ret = item.return_app
            req_id = f"RA-{current_date.replace('-', '')}-{req_num:04d}"
            writer.writerow([
                req_id,
                ret.supplier,
                ret.product,
                ret.batch,
                ret.location,
                ret.quantity,
                ret.remaining_days,
                f"{int(ret.return_discount_rate*100)}%",
                f"{ret.estimated_refund:.2f}",
                f"{ret.shipping_cost:.2f}",
                f"{ret.net_recovery:.2f}",
                {"supplier": "供应商承担", "buyer": "买方承担", "split": "双方各50%"}.get(ret.shipping_borne_by, ret.shipping_borne_by),
                item.selection_reason,
            ])
            supplier_totals[ret.supplier]["qty"] += ret.quantity
            supplier_totals[ret.supplier]["refund"] += ret.estimated_refund
            supplier_totals[ret.supplier]["shipping"] += ret.shipping_cost
            supplier_totals[ret.supplier]["net"] += ret.net_recovery
            req_num += 1

        writer.writerow([])
        writer.writerow(["按供应商汇总"])
        writer.writerow(["供应商", "退货批次数", "退货总数量", "预估总退款(元)", "我方总运费(元)", "总净回收(元)"])
        for supplier, totals in sorted(supplier_totals.items()):
            count = len([i for i in return_items if i.return_app.supplier == supplier])
            writer.writerow([
                supplier, count, totals["qty"],
                f"{totals['refund']:.2f}", f"{totals['shipping']:.2f}", f"{totals['net']:.2f}"
            ])

    return filepath


def write_exception_list(
    disposal_items: List[DisposalItem],
    dirty_records: List[DirtyRecord],
    output_dir: str,
    current_date: str,
):
    filepath = os.path.join(output_dir, f"处置异常清单_{current_date}.csv")

    with open(filepath, "w", encoding="utf-8-sig", newline="") as f:
        writer = csv.writer(f)
        writer.writerow([
            "异常类型", "商品", "批次", "所在仓或门店",
            "库存数量", "剩余天数", "异常原因", "建议处理"
        ])

        for item in disposal_items:
            if item.action == "报废":
                writer.writerow([
                    "已过期需报损",
                    item.record.product,
                    item.record.batch,
                    item.record.location,
                    item.record.quantity,
                    item.record.remaining_days,
                    "商品已过期，无销售或退货价值",
                    "尽快销毁处理，记录损失并追责"
                ])

        for item in disposal_items:
            if item.action == "供应商退货":
                continue
            if item.action == "跨店调拨":
                continue
            has_issue = False
            issue_reasons = []
            for opt in item.all_options:
                if opt.action == "退货" and not opt.feasible:
                    has_issue = True
                    issue_reasons.append(opt.reason)
            if has_issue:
                writer.writerow([
                    "不符合退货条件",
                    item.record.product,
                    item.record.batch,
                    item.record.location,
                    item.record.quantity,
                    item.record.remaining_days,
                    "; ".join(issue_reasons),
                    f"已选择: {item.action}。{item.selection_reason}"
                ])

        for dr in dirty_records:
            writer.writerow([
                "数据异常",
                dr.raw_data.get("商品", ""),
                dr.raw_data.get("批次", ""),
                dr.raw_data.get("所在仓或门店", ""),
                dr.raw_data.get("库存数量", ""),
                "",
                "; ".join(dr.errors),
                "请核对原始数据后重新导入"
            ])

    return filepath


def write_execution_log(log: ExecutionLog, output_dir: str):
    filepath = os.path.join(output_dir, f"执行记录_{log.timestamp}.json")
    with open(filepath, "w", encoding="utf-8") as f:
        json.dump(log.__dict__, f, ensure_ascii=False, indent=2)
    return filepath


def main():
    args = parse_args()

    if args.current_date:
        current_date = datetime.strptime(args.current_date, "%Y-%m-%d")
    else:
        current_date = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)

    current_date_str = current_date.strftime("%Y-%m-%d")

    try:
        thresholds = parse_thresholds(args.thresholds)
    except ValueError as e:
        print(f"[错误] {e}")
        sys.exit(1)

    os.makedirs(args.output_dir, exist_ok=True)

    print(f"{'='*60}")
    print(f"临期食品库存处置系统（含供应商退货协商）")
    print(f"{'='*60}")
    print(f"当前日期: {current_date_str}")
    print(f"输入目录: {args.input_dir}")
    print(f"输出目录: {args.output_dir}")
    print(f"临期阈值: 紧急≤{thresholds['emergency']}天, 高度≤{thresholds['high']}天, 中度≤{thresholds['mid']}天")
    print(f"缺货阈值: <{args.out_of_stock_threshold}件视为缺货")
    print(f"执行模式: {'正式工单' if args.confirm else '预案模式'}")
    print(f"{'='*60}\n")

    print("[0/7] 加载供应商退货规则...")
    supplier_rules = load_supplier_rules(args.input_dir)
    print(f"      已加载 {len(supplier_rules)} 家供应商退货规则")
    for s, r in supplier_rules.items():
        print(f"        {s}: 剩余≥{r.min_remaining_days_ratio:.0%}, 退款{r.return_discount_rate:.0%}, 运费{''.join({'supplier':'供应商承担','buyer':'买方承担','split':'双方分摊'}[r.shipping_borne_by])}")

    print("\n[1/7] 扫描库存台账...")
    raw_records = read_csv_files(args.input_dir)
    print(f"      共读取 {len(raw_records)} 条记录，来自 {len(set(r['_source_file'] for r in raw_records))} 个文件")

    print("\n[2/7] 数据校验与清洗...")
    clean_records: List[InventoryRecord] = []
    dirty_records: List[DirtyRecord] = []
    seen_batches = set()

    for row in raw_records:
        record, dirty = validate_record(row, current_date, seen_batches, supplier_rules)
        if record:
            clean_records.append(record)
        if dirty:
            dirty_records.append(dirty)

    print(f"      正常数据: {len(clean_records)} 条")
    print(f"      脏数据: {len(dirty_records)} 条")

    if dirty_records:
        dirty_file = write_dirty_records(dirty_records, args.output_dir)
        print(f"      脏数据已单独输出: {os.path.basename(dirty_file)}")

    print("\n[3/7] 计算剩余保质期与临期分档...")
    tier_counts = defaultdict(int)
    for rec in clean_records:
        tier = classify_tier(rec.remaining_days, thresholds)
        rec.tier = tier
        tier_counts[tier] += 1
        if tier != "normal":
            exp_date = rec.expiry_date.strftime("%Y-%m-%d")
            sealed_note = "未开封" if rec.is_sealed else "已开封"
            print(f"      {get_tier_label(tier)}: {rec.product} ({rec.batch}) 供应商:{rec.supplier} {sealed_note} 剩余{rec.remaining_days}天，到期{exp_date}")

    print(f"\n      分档统计:")
    for tier in ["expired", "emergency", "high", "mid", "normal"]:
        print(f"        {get_tier_label(tier)}: {tier_counts[tier]} 条")

    print("\n[4/7] 库存分析与调拨建议...")
    location_stock = analyze_stock_by_location(clean_records)
    all_products = list(set(r.product for r in clean_records))

    oos = find_out_of_stock_locations(location_stock, all_products, args.out_of_stock_threshold)
    if oos:
        print(f"      发现缺货门店:")
        for loc, products in oos.items():
            print(f"        {loc}: {', '.join(products)}")

    transfers = generate_transfer_suggestions(
        clean_records,
        location_stock,
        args.out_of_stock_threshold,
        thresholds,
    )
    print(f"      生成调拨建议: {len(transfers)} 条")

    print("\n[5/7] 评估四种处置方式并选择最优方案...")
    print(f"      方式: 供应商退货 > 跨店调拨 > 降价促销 > 报损报废")
    print(f"      原则: 选择净收益/净回收金额最高的方案")
    disposal_items = generate_disposal_items(
        clean_records, transfers, thresholds, supplier_rules, args.shipping_cost_per_unit
    )
    print(f"      待处置批次: {len(disposal_items)} 条")

    return_count = len([i for i in disposal_items if i.return_app])
    transfer_count = len([i for i in disposal_items if i.transfer])
    discount_count = len([i for i in disposal_items if i.discount_rate and not i.transfer and not i.return_app])
    loss_count = len([i for i in disposal_items if i.action == "报废"])
    print(f"      其中: 退货{return_count}条, 调拨{transfer_count}条, 降价{discount_count}条, 报损{loss_count}条")

    plan_file = write_disposal_plan(disposal_items, thresholds, args.output_dir, current_date_str)
    print(f"      处置预案已生成: {os.path.basename(plan_file)}")

    supplier_file = write_supplier_return_summary(disposal_items, args.output_dir, current_date_str)
    print(f"      供应商退货汇总已生成: {os.path.basename(supplier_file)}")

    exception_file = write_exception_list(disposal_items, dirty_records, args.output_dir, current_date_str)
    print(f"      处置异常清单已生成: {os.path.basename(exception_file)}")

    print("\n[6/7] 生成处置汇总报告...")
    summary_file = write_summary(
        disposal_items,
        dirty_records,
        thresholds,
        args.output_dir,
        current_date_str,
        args.confirm,
    )
    print(f"      汇总报告已生成: {os.path.basename(summary_file)}")

    work_order_file = None
    if args.confirm:
        print("\n[7/7] 生成正式处置工单...")
        work_order_file = write_work_order(disposal_items, args.output_dir, current_date_str)
        print(f"      正式工单已生成: {os.path.basename(work_order_file)}")
    else:
        print("\n[7/7] 预案模式，跳过工单生成")
        print(f"      审核通过后请加 --confirm 参数生成正式工单")

    print("\n" + "="*60)
    print("执行记录")
    print("="*60)

    return_items = [i for i in disposal_items if i.return_app]
    return_summary = {
        "total_return_batches": len(return_items),
        "total_return_quantity": sum(i.return_app.quantity for i in return_items),
        "total_estimated_refund": sum(i.return_app.estimated_refund for i in return_items),
        "total_net_recovery": sum(i.return_app.net_recovery for i in return_items),
    }

    log = ExecutionLog(
        timestamp=datetime.now().strftime("%Y%m%d_%H%M%S"),
        input_dir=args.input_dir,
        output_dir=args.output_dir,
        confirm=args.confirm,
        thresholds=thresholds,
        total_records=len(raw_records),
        dirty_records=len(dirty_records),
        clean_records=len(clean_records),
        disposal_summary={
            get_tier_label(tier): tier_counts[tier] for tier in ["expired", "emergency", "high", "mid", "normal"]
        },
        work_order_count=len(disposal_items) if args.confirm else 0,
        return_summary=return_summary,
    )
    log_file = write_execution_log(log, args.output_dir)
    print(f"执行记录已保存: {os.path.basename(log_file)}")

    print("\n" + "="*60)
    if args.confirm:
        print("✓ 处置流程完成，所有文档已生成")
    else:
        print("⚠ 预案已生成，请审核确认后重新执行并加 --confirm 参数")
    print("="*60)


if __name__ == "__main__":
    main()
