"""Positive native RGB signatures for known PoE 2 empty slot artwork.

Signatures cover the complete cell interior, excluding only the shared outer
pixel used for grid ruling. Unrecognized UI scales or skins fail closed. No
screen, account content, tooltip or item pixels are stored here.
"""

from hashlib import sha256
from typing import Any

from winact_mcp.state.frames import FrameRefusal, Rectangle


_BACKPACK = frozenset({
    "4c3e9f69da0d73c560c7bc2fbba4b00431709f1f290439ff1c9f4e8043265019",  # pragma: allowlist secret -- UI pixel digest
    "35e6bee3a516012a10670ffe0d9f5d6419591a4d9dd456b9cbea283e0f1699e9",  # pragma: allowlist secret -- UI pixel digest
    "9d32a427f1b024474f7e11a85a1b69b10b7efe9360a353b40f0b434c1549ad10",  # pragma: allowlist secret -- UI pixel digest
    "08241d35af46bc20a530b2539c8120f876b01fcdcdb77653ee9c4259b406f2dc",  # pragma: allowlist secret -- UI pixel digest
    "0e953391fb691c5dd241e390b5cbb057f3c8a87792bf30aeaf7badcbc9bccd3c",  # pragma: allowlist secret -- UI pixel digest
    "12a761a16bf9b4b9ec46f1269c7809daa6ec80c23dd3ebeaffbff8333b3691d9",  # pragma: allowlist secret -- UI pixel digest
    "63cf96306b173b71728a8d85e440822d1e39f018df0990a946f0e5546656a233",  # pragma: allowlist secret -- UI pixel digest
    "a4eac8b08bd73aed2c7338ef70a85062b8e57b6d0b6b745e2e44359c001e7ace",  # pragma: allowlist secret -- UI pixel digest
    "b6f629e9f66e3fd85996803bc554491c956c97b555a6e78832a7f7d76ef4597b",  # pragma: allowlist secret -- UI pixel digest
    "c26acc76096be5f1bc6bfdc5aaac6347fb3c4d0f479a4f09f81f272209aa0b4f",  # pragma: allowlist secret -- UI pixel digest
    "dfb7ab06e8b91192aa43317ab4a837e7f97f119869e0898541987bb8f63101ea",  # pragma: allowlist secret -- UI pixel digest
    "e5fb17756ea77941411d9385d280e439e23100fe66b5ac17bfc5261bb9c92cab",  # pragma: allowlist secret -- UI pixel digest
    "f0d6be69a0948ea84778f1c5a22a8afe294c03cd799cff55f675a6a7e4e5aaca",  # pragma: allowlist secret -- UI pixel digest
    "fda15e87fe664e8bc76f637952cac82f456fd0fa9428990a91b9ff5522e7b72e",  # pragma: allowlist secret -- UI pixel digest
    "39fea4ccaa6c610f86b13354a56103f6bd54f12f46de8767dfffc45223bdfd2e",  # pragma: allowlist secret -- UI pixel digest
    "b50d32b618f59448ca528a125a9e858a4b978daaea9c79730ab5ac5f61a3711f",  # pragma: allowlist secret -- UI pixel digest
    "b9c4cbf0bbcb41a9455195274181f076bebfada544c8e5f4eaa45282cf5e75e9",  # pragma: allowlist secret -- UI pixel digest
    "abfb4f6024160e6c12351cffb3176734bbacc00ca0004797b87cb6204053fcb2",  # pragma: allowlist secret -- UI pixel digest
    "c462d5c15e4be3a2ae2454e090842f77c448c71ef65e769881b21d1ab1f3c5a9",  # pragma: allowlist secret -- UI pixel digest
    "cd9e4596faa6d9db92636e92cf7c79d397a127db37a174a578033104170d1fb3",  # pragma: allowlist secret -- UI pixel digest
})

# Relative to the upper-left backpack grid intersection.
_RIGHT_WEAPON_I = (626, -624, 286, 142)
_LEFT_WEAPON_I = (77, -624, 286, 142)
# Native inventory coordinates relative to the backpack lattice (x, y, h, w).
_NONWEAPON_SLOTS = {
    "helm": (351, -640, 142, 142),
    "belt": (351, -258, 77, 142),
    "ring_left": (249, -411, 71, 72),
    "ring_right": (525, -411, 71, 72),
}
_EQUIPMENT = {
    _LEFT_WEAPON_I: "28a39c95c1c130b12db0f16d887f1bd1dc2204a2f0870f3f60b5390a8579f3c1",  # pragma: allowlist secret -- UI pixel digest
    _RIGHT_WEAPON_I: "4327e86fbacc590d42d6465a6908e14a565e6138b72c0e62218c98a47deff4cf",  # pragma: allowlist secret -- UI pixel digest
    _NONWEAPON_SLOTS["helm"]: "b50d3cfa3e02d535b224083ce802f9034a4fcf6ecbb8b632333c3fb55722a322",  # pragma: allowlist secret -- UI pixel digest
    _NONWEAPON_SLOTS["belt"]: "2e6376ac223ecfeaf8832a00538fc32f4544afa2f0716439a6402f65ba02812f",  # pragma: allowlist secret -- UI pixel digest
}


# A partially rendered equipment panel can show the very same empty-ring
# background while the ring is still equipped. Require the simultaneously
# observed rendered right slot for this calibration, not both bare slot hashes.
_LEFT_RING_EMPTY = "de53c5f922edb3a04925405dd7eabb26d877ac823474fb2ca3983a48f1c12929"  # pragma: allowlist secret -- UI pixel digest
_RIGHT_RING_RENDERED = "dd3f8cc96404f29b2a04e0484cce10919b16ce9167192046ca0a6f5bc140512d"  # pragma: allowlist secret -- UI pixel digest


def left_ring_render_witness(box: Rectangle, grid_x: int, grid_y: int) -> Rectangle | None:
    if (box.left-grid_x, box.top-grid_y, box.height, box.width) != _NONWEAPON_SLOTS["ring_left"]:
        return None
    x, y, h, w = _NONWEAPON_SLOTS["ring_right"]
    return Rectangle(left=grid_x+x, top=grid_y+y, width=w, height=h)


def left_ring_companion_rendered(witness: Any) -> bool:
    return _interior_digest(witness) == _RIGHT_RING_RENDERED


def empty_left_ring_slot(slot: Any, witness: Any) -> bool:
    return _interior_digest(slot) == _LEFT_RING_EMPTY and left_ring_companion_rendered(witness)


# Native left-ring placement preview: the same full right slot, before and
# during the paired green redraw, plus the four strips around the left slot.
# No such signature is an empty-slot or item-identity witness.
_LEFT_RING_PREVIEW = (
    "4a2ee511f828e9cfcced611f4099459a81d32159f1b5bc3e497e7351b25f0b0b",  # pragma: allowlist secret -- UI pixel digest
    "e10acfd05b6296675405a378e8ab0f9f0e47ca46a73235579dcc05053e45b81a",  # pragma: allowlist secret -- UI pixel digest
    "044c8b0f2f0940a4c5055e42bf81b72cb0b5a5dee567d8e41f903735f16605ea",  # pragma: allowlist secret -- UI pixel digest
    "e78d4cf003029eb5467c7e160f541a4b57bc713f314f43fe281aca905844b7a1",  # pragma: allowlist secret -- UI pixel digest
    "f13658428dc0d36eb14e624d4531c101cc5192232227b2a085fa6fe660a70a32",  # pragma: allowlist secret -- UI pixel digest
)
_LEFT_RING_PREVIEW_GREEN = (
    "2606f919000b7d805a160b4bc5cd17cd46df11175da34667d1e00ff22e675f50",  # pragma: allowlist secret -- UI pixel digest
    "c136fd8f0c69df6a5850015b4a8d57069ebc8bef7c07eb1823334251983aab2a",  # pragma: allowlist secret -- UI pixel digest
    "fb51d5977dcc5b3add4f825892b958589695b2df1b94f3fee16b4be5cefb8807",  # pragma: allowlist secret -- UI pixel digest
    "27be49b2e92dd582d67fe2b7cd8957c8a3fea7001eef19c0a9166f5d80a10aef",  # pragma: allowlist secret -- UI pixel digest
    "8f344c70ed864e1c94e71e6a9d82128237472caabef93877bafcb06ea99473de",  # pragma: allowlist secret -- UI pixel digest
)


def left_ring_placement_feedback(clean: Any, current: Any, rim: tuple[Rectangle, ...],
                                 witness: Rectangle) -> bool:
    return all(sha256(box.crop(clean).tobytes()).hexdigest() == before
               and sha256(box.crop(current).tobytes()).hexdigest() == after
               for box, before, after in zip((*rim, witness), _LEFT_RING_PREVIEW, _LEFT_RING_PREVIEW_GREEN,
                                             strict=True))


def _interior_digest(pixels: Any) -> str:
    return sha256(pixels[1:-1, 1:-1].tobytes()).hexdigest()


def empty_backpack_cell(pixels: Any) -> bool:
    return all(70 <= side <= 71 for side in pixels.shape[:2]) and _interior_digest(pixels) in _BACKPACK


def empty_equipment_slot(pixels: Any, offset: tuple[int, int], *, held_feedback: bool = False) -> bool:
    key = (*offset, pixels.shape[0], pixels.shape[1])
    reference = _EQUIPMENT.get(key)
    if reference is None:
        return False
    actual = _interior_digest(pixels)
    if actual == reference:
        return True
    # Same empty Belt silhouette with native green equip feedback while the
    # item is parked elsewhere. Not accepted for an unheld destination.
    return (held_feedback and key == _NONWEAPON_SLOTS["belt"]
            and actual == "cfd62dbcd34f68c33f677af209f19d1916d6d863ca0724d16edb6c3b4d8aa1d8")  # pragma: allowlist secret -- UI pixel digest


def nonweapon_equipment(box: Rectangle, grid_x: int, grid_y: int) -> bool:
    key = (box.left-grid_x, box.top-grid_y, box.height, box.width)
    return key in _NONWEAPON_SLOTS.values()


def empty_equipment_reference(box: Rectangle, grid_x: int, grid_y: int) -> bool:
    key = (box.left-grid_x, box.top-grid_y, box.height, box.width)
    return key in _EQUIPMENT or key == _NONWEAPON_SLOTS["ring_left"]


_WEAPON_I_MARKER_Y = -648
_WEAPON_I_MARKERS = (
    (106, "5f95a63cbfc67d2d1b513f4af712a9a574147ae4417dec5afe7b01b36bfe9702"),  # pragma: allowlist secret -- UI pixel digest
    (658, "59e519e08ff7518c704fdcb53f509efc3c36cff01aa8d324f180caad5454989c"),  # pragma: allowlist secret -- UI pixel digest
)


_STRICT_WEAPON_MARKERS = (
    "35a5dd3a31d73bc13cdb4d9e3638797a75ceba8a3e59d30491699d47e123c4d4",  # pragma: allowlist secret -- UI pixel digest
    "f74dbdbad3bb4576bd90cc410341de07ba0a0f160ef32f44268b07ea31ec5730",  # pragma: allowlist secret -- UI pixel digest
)
_STRICT_WEAPON_RIMS = {
    _LEFT_WEAPON_I: (
        "db4ac96cee38ad2e03665ad067358fb76b522487e97c27a3ae952e9890fe52ea",  # pragma: allowlist secret -- UI pixel digest
        "714bb009844f084126adcb1cc9935bc1651d5f32b390fc4f1d142feec3312a61",  # pragma: allowlist secret -- UI pixel digest
        "bf768dcf550c101be57f941c51d51f726a02927f6abbb5adcca045ff36a921eb",  # pragma: allowlist secret -- UI pixel digest
        "70e802580f1232daea4faf0349f660b969943c8f3d0c9e210d91e443480eddad",  # pragma: allowlist secret -- UI pixel digest
    ),
    _RIGHT_WEAPON_I: (
        "bdd82247455180b357c104eea937d81c90f32ba533b2961aad4ff2bf3dfe0f41",  # pragma: allowlist secret -- UI pixel digest
        "63f26d9619da9d308801b4cf868b2170bf7a7715f470fb39f8e827c80fa628a5",  # pragma: allowlist secret -- UI pixel digest
        "9149895cf99ec929de1de71d684e6fd53bc1e7da618f67e22978fdc1bd2bdcf0",  # pragma: allowlist secret -- UI pixel digest
        "8b7f71d8de740e352e20ab127d48a1dfd984d738384860089b6efddb0c9233bf",  # pragma: allowlist secret -- UI pixel digest
    ),
}


def strict_weapon_feedback(pixels: Any, markers: tuple[Rectangle, ...], rim: tuple[Rectangle, ...],
                           equipment: Rectangle, grid_x: int, grid_y: int) -> bool:
    reference = _STRICT_WEAPON_RIMS.get((equipment.left-grid_x, equipment.top-grid_y,
                                        equipment.height, equipment.width))
    return reference is not None and all(sha256(box.crop(pixels).tobytes()).hexdigest() == digest
                                         for box, digest in zip((*markers, *rim),
                                                                (*_STRICT_WEAPON_MARKERS, *reference), strict=True))


def green_feedback(current: Any, clean: Any, *, rim: bool = False) -> bool:
    """Verify a local green overlay with bounded per-pixel changes and preserved edges."""
    import numpy as np

    old = clean.astype(np.int16)
    new = current.astype(np.int16)
    r, g, b = np.moveaxis(new - old, -1, 0)
    dye = 2*g - r - b
    # Green adds more light than red/blue; bright trim can darken in all three.
    unchanged = np.maximum.reduce((abs(r), abs(g), abs(b))) <= 2
    tint = ((dye >= 1) & (dye <= 120) & (abs(r - b) <= 16)
            & (r >= -52) & (r <= 30) & (b >= -52) & (b <= 30) & (abs(g) <= 68))
    if float((tint & (dye >= 12)).mean()) < .12 or not (unchanged | tint).all():
        return False
    # Compare edges along both axes without accepting a uniform fill or translation.
    # Red/blue carry the outlines through the green wash.
    old = old[..., 0] + old[..., 2]
    new = new[..., 0] + new[..., 2]
    for axis in (0, 1):
        a, b = np.diff(old, axis=axis), np.diff(new, axis=axis)
        strong = abs(a) >= 26
        missing = int((((a[strong] > 0) != (b[strong] > 0)) | (abs(b[strong]) * 4 < abs(a[strong]))).sum())
        added = int(((abs(a) < 10) & (abs(b) >= 32)).sum())
        if missing > (int(strong.sum()) // 40 if rim else 0) or added > (a.size // 60 if rim else 0):
            return False
    return True


def weapon_i_selector_feedback(current: Any, clean: Any) -> bool:
    """Keep the cap geometry and both numeral glyphs, even under a green gradient."""
    import numpy as np

    if not np.array_equal(current[:6], clean[:6]):
        return False
    old = clean[6:13, :, 0].astype(np.int16)
    new = current[6:13, :, 0].astype(np.int16)
    return bool((abs(old - new) <= 8).all() and green_feedback(current[6:], clean[6:]))


def weapon_set_i_guards(grid_x: int, grid_y: int, pixels: Any) -> tuple[Rectangle, ...]:
    # The supplied grid nominates both snapshots; it cannot opt out of them.
    top = grid_y + _WEAPON_I_MARKER_Y
    height, width = pixels.shape[:2]
    if top < 0 or top + 23 > height or any(
        not 0 <= grid_x + dx <= width - 80 for dx, _ in _WEAPON_I_MARKERS
    ):
        raise FrameRefusal("equipment_weapon_set_unverified")
    guards = tuple(Rectangle(left=grid_x + dx, top=top, width=80, height=23) for dx, _ in _WEAPON_I_MARKERS)
    if not all(sha256(box.crop(pixels).tobytes()).hexdigest() == expected
               for box, (_, expected) in zip(guards, _WEAPON_I_MARKERS, strict=True)):
        raise FrameRefusal("equipment_weapon_set_unverified")
    return guards


