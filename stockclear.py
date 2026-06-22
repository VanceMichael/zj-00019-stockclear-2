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
class InventoryRecord:
    product: str
    batch: str
    production_date: datetime
    shelf_life_days: int
    location: str
    quantity: int
    source_file: str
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


@dataclass
class DisposalItem:
    record: InventoryRecord
    tier: str
    action: str
    transfer: Optional[TransferSuggestion] = None
    discount_rate: Optional[float] = None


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
    row: Dict, current_date: datetime, seen_batches: set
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
                suggestions.append(
                    TransferSuggestion(
                        product=product,
                        batch=rec.batch,
                        from_location=rec.location,
                        to_location=oos_location,
                        quantity=transfer_qty,
                        remaining_days=rec.remaining_days,
                    )
                )
                rec.quantity -= transfer_qty
                needs[oos_location] -= transfer_qty
                location_stock[rec.location][product] -= transfer_qty
                location_stock[oos_location][product] += transfer_qty

    return suggestions


def generate_disposal_items(
    records: List[InventoryRecord],
    transfers: List[TransferSuggestion],
    thresholds: Dict[str, int],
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

        if tier == "expired":
            action = "报废"
        elif tier == "emergency":
            action = "紧急降价促销"
        elif tier == "high":
            if batch_transfers:
                action = "调拨+降价"
            else:
                action = "降价促销"
        elif tier == "mid":
            if batch_transfers:
                action = "跨店调拨"
            else:
                action = "关注并准备促销"
        else:
            action = "正常销售"

        discount_rate = None
        if tier == "emergency":
            discount_rate = 0.5
        elif tier == "high" and "降价" in action:
            discount_rate = 0.7

        if batch_transfers:
            for t in batch_transfers:
                items.append(
                    DisposalItem(
                        record=InventoryRecord(
                            product=rec.product,
                            batch=rec.batch,
                            production_date=rec.production_date,
                            shelf_life_days=rec.shelf_life_days,
                            location=rec.location,
                            quantity=t.quantity,
                            source_file=rec.source_file,
                            remaining_days=rec.remaining_days,
                            expiry_date=rec.expiry_date,
                        ),
                        tier=tier,
                        action="跨店调拨",
                        transfer=t,
                    )
                )
            if rec.quantity > 0:
                remaining_action = action.replace("调拨+", "")
                items.append(
                    DisposalItem(
                        record=InventoryRecord(
                            product=rec.product,
                            batch=rec.batch,
                            production_date=rec.production_date,
                            shelf_life_days=rec.shelf_life_days,
                            location=rec.location,
                            quantity=rec.quantity,
                            source_file=rec.source_file,
                            remaining_days=rec.remaining_days,
                            expiry_date=rec.expiry_date,
                        ),
                        tier=tier,
                        action=remaining_action if remaining_action else action,
                        discount_rate=discount_rate,
                    )
                )
        else:
            items.append(
                DisposalItem(
                    record=rec,
                    tier=tier,
                    action=action,
                    discount_rate=discount_rate,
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
            "所在仓或门店", "库存数量", "处置建议", "折扣率", "调出门店", "调入门店", "调拨数量"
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
                writer.writerow([
                    tier_label[tier],
                    rec.product,
                    rec.batch,
                    rec.production_date.strftime("%Y-%m-%d"),
                    rec.expiry_date.strftime("%Y-%m-%d"),
                    rec.remaining_days,
                    rec.location,
                    rec.quantity,
                    item.action,
                    f"{int(item.discount_rate*10)}折" if item.discount_rate else "",
                    transfer.from_location if transfer else "",
                    transfer.to_location if transfer else "",
                    transfer.quantity if transfer else "",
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

    for item in disposal_items:
        tier_stats[item.tier]["count"] += 1
        tier_stats[item.tier]["quantity"] += item.record.quantity
        action_stats[item.action]["count"] += 1
        action_stats[item.action]["quantity"] += item.record.quantity
        if item.transfer:
            transfer_stats["count"] += 1
            transfer_stats["quantity"] += item.transfer.quantity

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

        if transfer_stats["count"] > 0:
            f.write(f"## 四、调拨明细\n\n")
            f.write(f"共生成 {transfer_stats['count']} 条调拨建议，涉及 {transfer_stats['quantity']} 件商品：\n\n")
            f.write("| 商品 | 调出 | 调入 | 数量 | 剩余天数 |\n")
            f.write("|------|------|------|------|----------|\n")
            for item in disposal_items:
                if item.transfer:
                    t = item.transfer
                    f.write(f"| {t.product} | {t.from_location} | {t.to_location} | {t.quantity} | {t.remaining_days} |\n")
            f.write("\n")

        f.write(f"## 五、下一步操作\n\n")
        if not confirm:
            f.write(f"请审核本预案及《临期处置预案_{current_date}.csv》，确认无误后执行：\n\n")
            f.write(f"```bash\n")
            f.write(f"python3 stockclear.py --confirm --input-dir ./examples --output-dir ./output\n")
            f.write(f"```\n")
        else:
            f.write(f"本预案已确认，正式工单已生成。请按《正式处置工单_{current_date}.csv》执行。\n")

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
            "目标仓或门店", "数量", "截止日期", "折扣率", "执行人", "执行状态"
        ])
        order_num = 1
        for item in sorted(disposal_items, key=lambda x: x.record.remaining_days):
            rec = item.record
            prefix = "WO"
            if item.tier == "expired":
                prefix = "SC"
            elif item.transfer:
                prefix = "TR"
            elif "降价" in item.action:
                prefix = "DS"

            order_id = f"{prefix}-{current_date.replace('-', '')}-{order_num:04d}"
            target = item.transfer.to_location if item.transfer else ""
            deadline = rec.expiry_date.strftime("%Y-%m-%d")
            discount = f"{int(item.discount_rate*10)}折" if item.discount_rate else ""

            writer.writerow([
                order_id,
                item.action,
                rec.product,
                rec.batch,
                rec.location,
                target,
                rec.quantity,
                deadline,
                discount,
                "",
                "待执行",
            ])
            order_num += 1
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
    print(f"临期食品库存处置系统")
    print(f"{'='*60}")
    print(f"当前日期: {current_date_str}")
    print(f"输入目录: {args.input_dir}")
    print(f"输出目录: {args.output_dir}")
    print(f"临期阈值: 紧急≤{thresholds['emergency']}天, 高度≤{thresholds['high']}天, 中度≤{thresholds['mid']}天")
    print(f"缺货阈值: <{args.out_of_stock_threshold}件视为缺货")
    print(f"执行模式: {'正式工单' if args.confirm else '预案模式'}")
    print(f"{'='*60}\n")

    print("[1/6] 扫描库存台账...")
    raw_records = read_csv_files(args.input_dir)
    print(f"      共读取 {len(raw_records)} 条记录，来自 {len(set(r['_source_file'] for r in raw_records))} 个文件")

    print("\n[2/6] 数据校验与清洗...")
    clean_records: List[InventoryRecord] = []
    dirty_records: List[DirtyRecord] = []
    seen_batches = set()

    for row in raw_records:
        record, dirty = validate_record(row, current_date, seen_batches)
        if record:
            clean_records.append(record)
        if dirty:
            dirty_records.append(dirty)

    print(f"      正常数据: {len(clean_records)} 条")
    print(f"      脏数据: {len(dirty_records)} 条")

    if dirty_records:
        dirty_file = write_dirty_records(dirty_records, args.output_dir)
        print(f"      脏数据已单独输出: {os.path.basename(dirty_file)}")

    print("\n[3/6] 计算剩余保质期与临期分档...")
    tier_counts = defaultdict(int)
    for rec in clean_records:
        tier = classify_tier(rec.remaining_days, thresholds)
        tier_counts[tier] += 1
        if tier != "normal":
            exp_date = rec.expiry_date.strftime("%Y-%m-%d")
            print(f"      {get_tier_label(tier)}: {rec.product} ({rec.batch}) 剩余{rec.remaining_days}天，到期{exp_date}")

    print(f"\n      分档统计:")
    for tier in ["expired", "emergency", "high", "mid", "normal"]:
        print(f"        {get_tier_label(tier)}: {tier_counts[tier]} 条")

    print("\n[4/6] 库存分析与调拨建议...")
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

    print("\n[5/6] 生成处置方案...")
    disposal_items = generate_disposal_items(clean_records, transfers, thresholds)
    print(f"      待处置批次: {len(disposal_items)} 条")

    plan_file = write_disposal_plan(disposal_items, thresholds, args.output_dir, current_date_str)
    print(f"      处置预案已生成: {os.path.basename(plan_file)}")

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
        print("\n[6/6] 生成正式处置工单...")
        work_order_file = write_work_order(disposal_items, args.output_dir, current_date_str)
        print(f"      正式工单已生成: {os.path.basename(work_order_file)}")
    else:
        print("\n[6/6] 预案模式，跳过工单生成")
        print(f"      审核通过后请加 --confirm 参数生成正式工单")

    print("\n" + "="*60)
    print("执行记录")
    print("="*60)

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
