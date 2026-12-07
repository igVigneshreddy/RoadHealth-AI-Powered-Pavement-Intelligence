import torch
import torch.nn as nn
import torchvision
from torchvision.models.detection import fasterrcnn_resnet50_fpn, FasterRCNN_ResNet50_FPN_Weights
from torchvision.models.detection import fasterrcnn_mobilenet_v3_large_fpn, FasterRCNN_MobileNet_V3_Large_FPN_Weights
from torchvision.models.detection.faster_rcnn import FastRCNNPredictor

DEFECT_CLASSES = {
    0: "__background__",
    1: "Longitudinal Crack",
    2: "Transverse Crack",
    3: "Alligator Crack",
    4: "Pothole"
}

def create_faster_rcnn_model(num_classes=5, backbone="resnet50", pretrained=True):
    """
    Creates a Faster R-CNN model with Feature Pyramid Network (FPN) backbone
    and custom defect classification and bounding-box regression head.
    
    Classes:
      0: __background__
      1: Longitudinal Crack
      2: Transverse Crack
      3: Alligator Crack
      4: Pothole
    """
    if backbone == "resnet50":
        weights = FasterRCNN_ResNet50_FPN_Weights.DEFAULT if pretrained else None
        model = fasterrcnn_resnet50_fpn(weights=weights)
    elif backbone == "mobilenet_v3":
        weights = FasterRCNN_MobileNet_V3_Large_FPN_Weights.DEFAULT if pretrained else None
        model = fasterrcnn_mobilenet_v3_large_fpn(weights=weights)
    else:
        raise ValueError(f"Unsupported backbone: {backbone}. Choose 'resnet50' or 'mobilenet_v3'")
        
    # Replace the pre-trained classification & bounding box head with our 5 classes
    in_features = model.roi_heads.box_predictor.cls_score.in_features
    model.roi_heads.box_predictor = FastRCNNPredictor(in_features, num_classes)
    
    return model

if __name__ == "__main__":
    print("Testing Faster R-CNN architecture creation...")
    # Test model instantiation
    model = create_faster_rcnn_model(num_classes=5, backbone="mobilenet_v3", pretrained=False)
    model.eval()
    x = [torch.rand(3, 300, 300)]
    predictions = model(x)
    print("Faster R-CNN instantiated successfully!")
    print("Sample prediction keys:", predictions[0].keys())
