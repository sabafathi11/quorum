"""SAM 3.1 multiplex tracker: loading, LoRA, and the rollout used by training and evaluation."""
import torch
import torch.nn as nn
from torch.nn.utils import parametrize

from common import CHECKPOINT


def load_tracker(checkpoint=CHECKPOINT, device='cuda'):
    """The tracker the runtime uses, with the detector's vision backbone attached."""
    from safetensors.torch import load_file
    from sam3.model.vl_combiner import TriHeadVisionOnly
    from sam3.model_builder import build_sam3_multiplex_video_model

    # The tracker expects the SAM3 neck outputs grouped (same patch the service applies).
    if not getattr(TriHeadVisionOnly, '_nested', False):
        original = TriHeadVisionOnly.forward_image

        def forward_image(self, *args, **kwargs):
            out = original(self, *args, **kwargs)
            if 'vision_features' in out:
                out['sam3_out'] = {k: out.pop(k) for k in
                                   ('vision_features', 'vision_mask', 'vision_pos_enc', 'backbone_fpn')}
            return out

        TriHeadVisionOnly.forward_image = forward_image
        TriHeadVisionOnly._nested = True

    model = build_sam3_multiplex_video_model(checkpoint_path=None, load_from_HF=False,
                                             strict_state_dict_loading=False, device='cpu')
    state = {}
    for key, value in load_file(str(checkpoint)).items():
        for prefix, new in (('tracker.model.', ''), ('detector.backbone.vision_backbone.', 'backbone.vision_backbone.')):
            if key.startswith(prefix):
                state[new + key[len(prefix):]] = value.float()
    missing, unexpected = model.load_state_dict(state, strict=False)
    # freqs_cis are position tables the model computes itself; text is unused
    missing = [k for k in missing if not k.startswith('backbone.text.') and not k.endswith('.freqs_cis')]
    if missing or unexpected:
        raise RuntimeError(f'checkpoint mismatch: {len(missing)} missing {missing[:5]}, '
                           f'{len(unexpected)} unexpected {unexpected[:5]}')
    return model.to(device).eval().requires_grad_(False)


class LoRA(nn.Module):
    """W + B A, applied to the weight itself so it holds however the layer is called."""

    def __init__(self, weight, rank):
        super().__init__()
        out_dim, in_dim = weight.shape
        self.A = nn.Parameter(torch.empty(rank, in_dim, device=weight.device))
        self.B = nn.Parameter(torch.zeros(out_dim, rank, device=weight.device))
        nn.init.kaiming_uniform_(self.A, a=5 ** 0.5)

    def forward(self, weight):
        return weight + self.B @ self.A


def add_lora(model, rank):
    """LoRA on every linear layer of the memory attention. Returns {name: LoRA}."""
    layers = {}
    for name, module in list(model.transformer.named_modules()):
        if isinstance(module, nn.Linear):
            lora = LoRA(module.weight, rank)
            parametrize.register_parametrization(module, 'weight', lora)
            module.parametrizations.weight.original.requires_grad_(False)
            layers[f'transformer.{name}'] = lora
    return layers


def lora_state(layers):
    return {n: {'A': m.A.detach().cpu(), 'B': m.B.detach().cpu()} for n, m in layers.items()}


def load_lora(layers, state):
    assert set(layers) == set(state), 'LoRA layers differ from the saved ones'
    with torch.no_grad():
        for name, lora in layers.items():
            lora.A.copy_(state[name]['A'])
            lora.B.copy_(state[name]['B'])


def image_features(model, images):
    """Backbone features for each frame of a clip (T,3,1008,1008). The backbone is frozen."""
    from sam3.model.data_misc import NestedTensor
    for image in images:       # one at a time, so long clips do not pile up on the GPU
        with torch.no_grad():
            out = model.forward_image(NestedTensor(tensors=image[None], mask=None), need_sam3_out=True,
                                      need_interactive_out=True, need_propagation_out=True)
            features = model._prepare_backbone_features(out)
        yield features


def rollout(model, images, first_masks, random_slots=False):
    """Prompt with masks on frame 0 and track through the clip, exactly one memory step per frame.

    images (T,3,H,W), first_masks (N,1,1152,1152). Returns one dict per frame t >= 1:
    masks (N,M,288,288) logits, ious (N,M), score (N,1), best (N,288,288) logits.
    """
    n = first_masks.shape[0]
    features = image_features(model, images)
    slots = model.multiplex_controller.get_state(n, device=images.device, dtype=torch.float32,
                                                 random=random_slots)
    memory = {'cond_frame_outputs': {}, 'non_cond_frame_outputs': {}}
    outputs = []
    for t, feats in enumerate(features):
        out = model.track_step(
            frame_idx=t, is_init_cond_frame=t == 0,
            backbone_features_interactive=feats['interactive'],
            backbone_features_propagation=feats['sam2_backbone_out'],
            image=images[t][None], point_inputs=None,
            mask_inputs=first_masks if t == 0 else None, gt_masks=None,
            frames_to_add_correction_pt=[], output_dict=memory, num_frames=len(images),
            run_mem_encoder=True, multiplex_state=slots)
        memory['cond_frame_outputs' if t == 0 else 'non_cond_frame_outputs'][t] = out
        if t:
            outputs.append({'masks': out['multistep_pred_multimasks'][0],
                            'ious': out['multistep_pred_ious'][0],
                            'score': out['multistep_object_score_logits'][0],
                            'best': out['multistep_pred_masks'][:, 0]})
    return outputs
