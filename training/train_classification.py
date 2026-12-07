import os
import sys
import random
import time
import json
from pathlib import Path
import numpy as np
import torch
import torch.nn as nn
from torch.utils.data import Dataset, DataLoader
from torchvision import transforms
from PIL import Image, ImageFilter
from sklearn.metrics import accuracy_score, precision_recall_fscore_support, confusion_matrix

# Ensure capstone root is in path
ROOT_DIR = Path(r"c:\Users\vigne\Desktop\capstone")
sys.path.append(str(ROOT_DIR))

from models.classification.custom_cnn import CustomRoadCNN

# Set reproducible random seeds
def seed_everything(seed=42):
    random.seed(seed)
    np.random.seed(seed)
    torch.manual_seed(seed)

seed_everything(42)

class RoadClassificationDataset(Dataset):
    """
    Dataset for Road Image Suitability and Pavement Type Classification.
    
    Classes for Suitability:
      0: Usable Road Image (Sharp, valid asphalt/pavement)
      1: Unsuitable / Blurry / Non-Road (Blurred, corrupted, non-road visual)
    """
    def __init__(self, samples, transform=None):
        self.samples = samples  # List of (path, label)
        self.transform = transform

    def __len__(self):
        return len(self.samples)

    def __getitem__(self, idx):
        path, label, is_unsuitable = self.samples[idx]
        img = Image.open(path).convert("RGB")
        
        # Apply synthetic degradation if marked as unsuitable
        if is_unsuitable:
            # Heavy Gaussian blur or low contrast to represent unsuitable scan
            img = img.filter(ImageFilter.GaussianBlur(radius=random.uniform(5.0, 10.0)))
            
        if self.transform:
            img = self.transform(img)
            
        return img, torch.tensor(label, dtype=torch.long)

def build_classification_manifest(base_dir, max_samples=1200):
    img_dir = base_dir / "dataset_11k_yolo4class" / "train" / "images"
    all_imgs = list(img_dir.glob("*.jpg"))
    random.shuffle(all_imgs)
    
    usable_pool = all_imgs[:max_samples // 2]
    unsuitable_pool = all_imgs[max_samples // 2: max_samples]
    
    samples = []
    # Class 0: Usable Road (label=0)
    for p in usable_pool:
        samples.append((p, 0, False))
        
    # Class 1: Unsuitable / Blurry (label=1)
    for p in unsuitable_pool:
        samples.append((p, 1, True))
        
    random.shuffle(samples)
    
    # 70% Train, 20% Val, 10% Test split
    n = len(samples)
    n_train = int(n * 0.70)
    n_val = int(n * 0.20)
    
    train_samples = samples[:n_train]
    val_samples = samples[n_train:n_train + n_val]
    test_samples = samples[n_train + n_val:]
    
    return train_samples, val_samples, test_samples

def train_classifier(epochs=3, batch_size=16, lr=1e-3):
    print("=" * 70)
    print("STAGE 1: TRAINING CUSTOM CNN CLASSIFICATION MODEL")
    print("=" * 70)
    
    device = torch.device("cpu")
    print(f"Device: {device}")
    
    train_samples, val_samples, test_samples = build_classification_manifest(ROOT_DIR, max_samples=600)
    print(f"Dataset split: Train={len(train_samples)}, Val={len(val_samples)}, Test={len(test_samples)}")
    
    train_transform = transforms.Compose([
        transforms.Resize((224, 224)),
        transforms.RandomHorizontalFlip(p=0.5),
        transforms.RandomRotation(degrees=10),
        transforms.ColorJitter(brightness=0.2, contrast=0.2),
        transforms.ToTensor(),
        transforms.Normalize(mean=[0.485, 0.456, 0.406], std=[0.229, 0.224, 0.225])
    ])
    
    eval_transform = transforms.Compose([
        transforms.Resize((224, 224)),
        transforms.ToTensor(),
        transforms.Normalize(mean=[0.485, 0.456, 0.406], std=[0.229, 0.224, 0.225])
    ])
    
    train_loader = DataLoader(RoadClassificationDataset(train_samples, transform=train_transform), batch_size=batch_size, shuffle=True)
    val_loader = DataLoader(RoadClassificationDataset(val_samples, transform=eval_transform), batch_size=batch_size, shuffle=False)
    test_loader = DataLoader(RoadClassificationDataset(test_samples, transform=eval_transform), batch_size=batch_size, shuffle=False)
    
    model = CustomRoadCNN(num_classes=2).to(device)
    criterion = nn.CrossEntropyLoss()
    optimizer = torch.optim.AdamW(model.parameters(), lr=lr, weight_decay=1e-4)
    
    out_dir = ROOT_DIR / "outputs" / "classification"
    out_dir.mkdir(parents=True, exist_ok=True)
    best_weights_path = ROOT_DIR / "models" / "classification" / "best_classifier.pth"
    best_weights_path.parent.mkdir(parents=True, exist_ok=True)
    
    best_val_acc = 0.0
    history = {"train_loss": [], "val_loss": [], "val_acc": []}
    
    start_time = time.time()
    for epoch in range(1, epochs + 1):
        model.train()
        running_loss = 0.0
        correct = 0
        total = 0
        
        for images, targets in train_loader:
            images, targets = images.to(device), targets.to(device)
            optimizer.zero_grad()
            outputs = model(images)
            loss = criterion(outputs, targets)
            loss.backward()
            optimizer.step()
            
            running_loss += loss.item() * images.size(0)
            _, predicted = outputs.max(1)
            total += targets.size(0)
            correct += predicted.eq(targets).sum().item()
            
        epoch_train_loss = running_loss / total
        epoch_train_acc = correct / total
        
        # Validation
        model.eval()
        val_loss = 0.0
        val_correct = 0
        val_total = 0
        with torch.no_grad():
            for images, targets in val_loader:
                images, targets = images.to(device), targets.to(device)
                outputs = model(images)
                loss = criterion(outputs, targets)
                val_loss += loss.item() * images.size(0)
                _, predicted = outputs.max(1)
                val_total += targets.size(0)
                val_correct += predicted.eq(targets).sum().item()
                
        epoch_val_loss = val_loss / val_total
        epoch_val_acc = val_correct / val_total
        
        history["train_loss"].append(epoch_train_loss)
        history["val_loss"].append(epoch_val_loss)
        history["val_acc"].append(epoch_val_acc)
        
        print(f"Epoch [{epoch}/{epochs}] - Train Loss: {epoch_train_loss:.4f}, Train Acc: {epoch_train_acc*100:.2f}% | Val Loss: {epoch_val_loss:.4f}, Val Acc: {epoch_val_acc*100:.2f}%")
        
        if epoch_val_acc > best_val_acc or epoch == 1:
            best_val_acc = epoch_val_acc
            torch.save({
                "epoch": epoch,
                "model_state_dict": model.state_dict(),
                "optimizer_state_dict": optimizer.state_dict(),
                "val_acc": epoch_val_acc,
                "val_loss": epoch_val_loss,
                "architecture": "CustomRoadCNN"
            }, best_weights_path)
            print(f"  --> Saved new best checkpoint to {best_weights_path}")
            
    total_time = time.time() - start_time
    print(f"\nTraining completed in {total_time:.2f}s! Best Val Accuracy: {best_val_acc*100:.2f}%")
    
    # Final Evaluation on Test Dataset
    print("\nEvaluating on independent Test Set...")
    checkpoint = torch.load(best_weights_path, map_location=device)
    model.load_state_dict(checkpoint["model_state_dict"])
    model.eval()
    
    y_true = []
    y_pred = []
    with torch.no_grad():
        for images, targets in test_loader:
            images = images.to(device)
            outputs = model(images)
            _, predicted = outputs.max(1)
            y_true.extend(targets.cpu().numpy().tolist())
            y_pred.extend(predicted.cpu().numpy().tolist())
            
    test_acc = accuracy_score(y_true, y_pred)
    prec, rec, f1, _ = precision_recall_fscore_support(y_true, y_pred, average="weighted", zero_division=0)
    cm = confusion_matrix(y_true, y_pred).tolist()
    
    test_report = {
        "test_accuracy": round(test_acc, 4),
        "precision": round(prec, 4),
        "recall": round(rec, 4),
        "f1_score": round(f1, 4),
        "confusion_matrix": cm,
        "classes": ["Usable Road Image", "Unsuitable / Blurry Image"],
        "history": history
    }
    
    with open(out_dir / "classification_metrics.json", "w") as f:
        json.dump(test_report, f, indent=2)
        
    print("=" * 70)
    print("CUSTOM CNN TEST EVALUATION RESULTS:")
    print(f"  Test Accuracy : {test_acc*100:.2f}%")
    print(f"  Precision     : {prec*100:.2f}%")
    print(f"  Recall        : {rec*100:.2f}%")
    print(f"  F1-Score      : {f1*100:.2f}%")
    print(f"  Confusion Matrix: {cm}")
    print(f"Report saved to: {out_dir / 'classification_metrics.json'}")
    print("=" * 70)

if __name__ == "__main__":
    train_classifier(epochs=3, batch_size=16, lr=1e-3)
