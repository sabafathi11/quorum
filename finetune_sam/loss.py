"""Mask, IoU and object-score losses, scored only where the label says something."""
import torch
import torch.nn.functional as F

FOCAL, DICE, IOU, SCORE = 20.0, 1.0, 1.0, 1.0


def clip_loss(outputs, gt, present, zone):
    """outputs: rollout() of frames 1..T-1. gt (T,N,288,288), present (T,N), zone (T,288,288).

    A frame with no label for a person adds nothing for that person. Pixels inside
    an ignore zone and outside the person's own mask are not scored.
    """
    total = gt.new_zeros((), dtype=torch.float32)
    parts = {'focal': 0.0, 'dice': 0.0, 'iou': 0.0, 'score': 0.0}
    count = 0
    for t, out in enumerate(outputs, start=1):
        who = present[t].nonzero()[:, 0]
        if not len(who):
            continue
        logits = out['masks'][who].float()                       # (n,M,h,w)
        target = gt[t][who][:, None].float().expand_as(logits)
        valid = (~(zone[t][None] & ~gt[t][who]))[:, None].float().expand_as(logits)

        bce = F.binary_cross_entropy_with_logits(logits, target, reduction='none')
        p = logits.sigmoid()
        p_t = p * target + (1 - p) * (1 - target)
        alpha = 0.25 * target + 0.75 * (1 - target)
        focal = (alpha * (1 - p_t) ** 2 * bce * valid).sum((2, 3)) / valid.sum((2, 3)).clamp(min=1)
        inter = (p * target * valid).sum((2, 3))
        dice = 1 - (2 * inter + 1) / ((p * valid).sum((2, 3)) + (target * valid).sum((2, 3)) + 1)

        best = (FOCAL * focal + DICE * dice).argmin(1)
        rows = torch.arange(len(who), device=best.device)
        with torch.no_grad():
            hard = (logits > 0).float() * valid
            truth = target * valid
            union = ((hard + truth) > 0).float().sum((2, 3)).clamp(min=1)
            actual = (hard * truth).sum((2, 3)) / union
        iou = (out['ious'][who].float().sigmoid() - actual).abs().mean(1)    # the head outputs logits
        score = F.binary_cross_entropy_with_logits(out['score'][who, 0].float(),
                                                   torch.ones(len(who), device=logits.device), reduction='none')
        f, d = focal[rows, best], dice[rows, best]
        total = total + (FOCAL * f + DICE * d + IOU * iou + SCORE * score).sum()
        for key, value in zip(parts, (f, d, iou, score)):
            parts[key] += value.sum().item()
        count += len(who)
    count = max(count, 1)
    return total / count, {k: v / count for k, v in parts.items()}


def frame_ious(outputs, gt, present, zone):
    """Mask IoU of every labelled person on every frame after the prompt, zones excluded."""
    ious = []
    for t, out in enumerate(outputs, start=1):
        truth = gt[t]
        predicted = (out['best'] > 0) & (out['score'][:, 0] > 0)[:, None, None]
        predicted &= ~(zone[t][None] & ~truth)
        union = (predicted | truth).sum((1, 2))
        iou = (predicted & truth).sum((1, 2)) / union.clamp(min=1)
        ious += iou[present[t]].tolist()
    return ious
