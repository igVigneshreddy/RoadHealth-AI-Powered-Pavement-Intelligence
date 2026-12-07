import json
from pathlib import Path

ROOT_DIR = Path(r"c:\Users\vigne\Desktop\capstone")


def generate_consolidated_report():
    print("=" * 72)
    print("ROADHEALTH AI: CONSOLIDATED MULTI-MODEL PERFORMANCE EVALUATION")
    print("=" * 72)

    cls_file = ROOT_DIR / "outputs" / "classification" / "classification_metrics.json"
    cnn10k_file = ROOT_DIR / "outputs" / "classification" / "defect_cnn_10k_metrics.json"
    det_file = ROOT_DIR / "outputs" / "detection" / "detection_metrics.json"
    seg_file = ROOT_DIR / "outputs" / "segmentation" / "segmentation_metrics.json"

    cls_data = json.loads(cls_file.read_text()) if cls_file.exists() else {}
    cnn10k_data = json.loads(cnn10k_file.read_text()) if cnn10k_file.exists() else {}
    det_data = json.loads(det_file.read_text()) if det_file.exists() else {}
    seg_data = json.loads(seg_file.read_text()) if seg_file.exists() else {}

    print("\n[1A] STAGE 1A: CUSTOM CNN SUITABILITY CLASSIFIER")
    print(f"  Test Accuracy : {cls_data.get('test_accuracy', 0)*100:.2f}% | F1: {cls_data.get('f1_score', 0)*100:.2f}%")

    print("\n[1B] STAGE 1B: 10,000+ IMAGE CUSTOM ROAD DEFECT CNN (Residual + SE Attention)")
    print(f"  Dataset Size  : {cnn10k_data.get('total_dataset_images', 0):,} images (Train={cnn10k_data.get('train_images', 0):,}, Val={cnn10k_data.get('val_images', 0):,}, Test={cnn10k_data.get('test_images', 0):,})")
    print(f"  Macro F1      : {cnn10k_data.get('test_macro_f1', 0)*100:.2f}% | Micro F1: {cnn10k_data.get('test_micro_f1', 0)*100:.2f}%")
    print(f"  Precision     : {cnn10k_data.get('test_macro_precision', 0)*100:.2f}% | Recall: {cnn10k_data.get('test_macro_recall', 0)*100:.2f}%")

    print("\n[2] STAGE 2: FASTER R-CNN OBJECT DETECTION (Potholes & Cracks)")
    print(f"  Optimal Conf  : {det_data.get('optimal_conf_threshold', 0.35)}")
    print(f"  Precision     : {det_data.get('precision', 0)*100:.2f}% | Recall: {det_data.get('recall', 0)*100:.2f}% | F1: {det_data.get('f1_score', 0)*100:.2f}%")
    print(f"  mAP@50        : {det_data.get('mAP50', 0)*100:.2f}%")

    print("\n[3] STAGE 3: CUSTOM U-NET IMAGE SEGMENTATION")
    print(f"  Mean IoU      : {seg_data.get('best_val_iou', 0)*100:.2f}% | Dice: {seg_data.get('best_val_dice', 0)*100:.2f}% | PixAcc: {seg_data.get('pixel_accuracy', 0)*100:.2f}%")

    consolidated = {
        "classification_suitability": cls_data,
        "classification_defect_10k": cnn10k_data,
        "detection": det_data,
        "segmentation": seg_data,
    }
    out_file = ROOT_DIR / "outputs" / "consolidated_evaluation_report.json"
    out_file.write_text(json.dumps(consolidated, indent=2))
    print(f"\n[OK] Consolidated report saved -> {out_file}")
    print("=" * 72)


if __name__ == "__main__":
    generate_consolidated_report()
