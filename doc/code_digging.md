# Information extracted from code digging

## Shift held and triggered

Internally, jump is considered differently if jump was just triggered, or maintained pressed. This can be used to produce glitched demo strings that attempts to jump once per frame (which does not allow for one jump per frame, however).

I digged into the code to check whether this can be done with inputs, but it's not the case. [Relevant part of the code](../external/n_v14_codedump.as#L11709-L11711):
```
var v3 = inList[PINPUT_J];
inList[PINPUT_J] = Key.isDown(this.KEYDEF_J);
inList[PINPUT_JTRIG] = inList[PINPUT_J] && !v3;
```

Manual tests have shown that this code is only called once per frame. Increasing the framerate to 80 or 120 fps does not allow to reset `inList[PINPUT_J]`.

## Why we can't jump on every frame

There are two layers of protections against jumping on every frame:
- when registering inputs ([here](../external/n_v14_codedump.as#L11709-L11711) and [here in demos](../external/n_v14_codedump.as#L12208))
- when using inputs to estimate whether to jump or not: logic returns if ninja is already in the jumping state ([here](../external/n_v14_codedump.as#L10908))

The consequence of this is that even if we found some kind of pause-buffering trick to bypass the first layer, we would still be blocked by the second layer. One frame has to pass for the ninja state to change.

Even if we remove these 2 protections through hacks, chimney jumps are still not possible on a one-jump-per-frame basis because the walls are too far away.

## L+R = nothing

We've been wondering for a while if holding left and right in a frame is strictly the same as doing nothing. [It is](../external/n_v14_codedump.as#L12176-L12178):

```
if (inList[PINPUT_L] && inList[PINPUT_R]) {
    inList[PINPUT_R] = false;
    inList[PINPUT_L] = false;
}
```

## Radius

Player radius is actually `12 * 0.8333333333333334 = 10.0000000000000008`. See [here](../decompiled_source/scripts/frame_1/DoAction_83.as#L11).

## Jumping on frame 1

I tried various things to be able to jump immediately on the frame after pressing jump. Since we can't press shift and jump at the same time, we have to resort to tricks:
- holding shift, pressing and releasing another key for 1 frame, then pressing space (while still holding shift),
- configuring jump to happen on space key, then just holding it when starting a level.

These methods work but do not produce an earlier jump. It turns out we already jump on frame 1, as seen in the demo string. The first frame is not an actual game frame.
