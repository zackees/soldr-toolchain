// Newer than any deployment target used here, so clang must emit a call to
// __isPlatformVersionAtLeast instead of folding the check at compile time.
#import <AppKit/AppKit.h>
#import <Metal/Metal.h>

int soldr_availability_probe(void)
{
    if (@available(macOS 14.0, *))
        return NSApp.isActive ? 14 : 1;
    if (__builtin_available(macOS 13.0, *))
        return MTLCreateSystemDefaultDevice() != nil ? 13 : 2;
    return 0;
}
