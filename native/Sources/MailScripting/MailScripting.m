#import "MailScripting.h"

#if !__has_feature(objc_arc)
#error "MailScripting is written for ARC; SwiftPM compiles Objective-C targets with it."
#endif

static id MailCTLMakeScriptingObject(SBApplication *app,
                                     NSString *className,
                                     NSDictionary<NSString *, id> *properties) {
    Class scriptingClass = [app classForScriptingClass:className];
    if (scriptingClass == nil) {
        return nil;
    }
    return [[scriptingClass alloc] initWithProperties:properties];
}

SBObject<MailOutgoingMessage> *_Nullable MailCTLMakeOutgoingMessage(
    SBApplication *app,
    NSDictionary<NSString *, id> *properties) {
    return MailCTLMakeScriptingObject(app, @"outgoing message", properties);
}

SBObject<MailRecipient> *_Nullable MailCTLMakeRecipient(SBApplication *app,
                                                        NSString *className,
                                                        NSString *address) {
    return MailCTLMakeScriptingObject(app, className, @{@"address": address});
}

@interface MailCTLEventErrorRecorder : NSObject <SBApplicationDelegate>
@property (nonatomic) NSInteger firstCode;
@end

@implementation MailCTLEventErrorRecorder
- (id)eventDidFail:(const AppleEvent *)event withError:(NSError *)error {
    if (self.firstCode == 0) {
        // An error with no code of its own still means the event failed.
        self.firstCode = error.code != 0 ? error.code : -1;
    }
    return nil;
}
@end

void MailCTLRecordEventErrors(SBApplication *app) {
    if (![(id)app.delegate isKindOfClass:[MailCTLEventErrorRecorder class]]) {
        app.delegate = [MailCTLEventErrorRecorder new];
    }
}

NSInteger MailCTLTakeEventError(SBApplication *app) {
    id delegate = app.delegate;
    if (![delegate isKindOfClass:[MailCTLEventErrorRecorder class]]) {
        return 0;
    }
    MailCTLEventErrorRecorder *recorder = delegate;
    NSInteger code = recorder.firstCode;
    recorder.firstCode = 0;
    return code;
}

void MailCTLSaveScriptingObject(SBObject<MailOutgoingMessage> *message) {
    [message saveIn:nil as:MailSaveableFileFormatNativeFormat];
}

SBObject<MailAccount> *_Nullable MailCTLAccountWithID(SBElementArray *accounts, NSString *identifier) {
    return [accounts objectWithID:identifier];
}

NSString *_Nullable MailCTLAccountID(SBObject<MailAccount> *_Nullable account) {
    return [(id<MailAccount>)account id];
}

SBObject<MailMailbox> *_Nullable MailCTLMailboxNamed(SBElementArray *mailboxes, NSString *name) {
    return [mailboxes objectWithName:name];
}

SBObject<MailMessage> *_Nullable MailCTLMessageWithID(SBElementArray *messages, NSInteger identifier) {
    // An Envelope Index row fits in 32 bits by a wide margin, and a 32-bit
    // integer is the form measured against Mail on 2026-09-22.
    NSNumber *number = (identifier >= INT32_MIN && identifier <= INT32_MAX)
        ? [NSNumber numberWithInt:(int)identifier]
        : [NSNumber numberWithLongLong:(long long)identifier];
    return [messages objectWithID:number];
}

NSArray<NSNumber *> *MailCTLMessageIDsMatching(SBElementArray *messages, NSPredicate *predicate) {
    id matches = [messages filteredArrayUsingPredicate:predicate];
    if (![matches isKindOfClass:[SBElementArray class]]) {
        return @[];
    }
    NSMutableArray<NSNumber *> *identifiers = [NSMutableArray array];
    for (id value in [(SBElementArray *)matches arrayByApplyingSelector:NSSelectorFromString(@"id")] ?: @[]) {
        if ([value isKindOfClass:[NSNumber class]]) {
            [identifiers addObject:value];
        }
    }
    return identifiers;
}

SBObject<MailOutgoingMessage> *_Nullable MailCTLReply(SBObject<MailMessage> *message, BOOL replyToAll) {
    return [message replyOpeningWindow:NO replyToAll:replyToAll];
}

SBObject<MailOutgoingMessage> *_Nullable MailCTLForward(SBObject<MailMessage> *message) {
    return [message forwardOpeningWindow:NO];
}

void MailCTLSetContent(SBObject<MailOutgoingMessage> *message, NSString *text) {
    // ScriptingBridge sends a string where the dictionary says rich text,
    // which is what `set content of theMessage to "..."` does in AppleScript.
    message.content = (SBObject<MailRichText> *)(id)text;
}

NSArray<NSString *> *MailCTLRemoveRecipients(SBElementArray *recipients, NSSet<NSString *> *addresses) {
    NSArray<NSString *> *current = MailCTLAddresses(recipients);
    NSMutableArray<NSString *> *removed = [NSMutableArray array];
    // Back to front, so each index still names the recipient it was read as.
    for (NSInteger index = (NSInteger)current.count - 1; index >= 0; index--) {
        if ([addresses containsObject:current[(NSUInteger)index].lowercaseString]) {
            [recipients removeObjectAtIndex:(NSUInteger)index];
            [removed addObject:current[(NSUInteger)index]];
        }
    }
    return removed;
}

void MailCTLAttachFile(SBApplication *app, SBObject<MailOutgoingMessage> *message, NSURL *url) {
    id attachment = MailCTLMakeScriptingObject(app, @"attachment", @{@"fileName": url});
    if (attachment == nil) {
        return;
    }
    [[[message content] attachments] addObject:attachment];
}

NSInteger MailCTLAttachmentCount(SBObject<MailOutgoingMessage> *message) {
    return (NSInteger)[[[message content] attachments] count];
}

void MailCTLCloseOutgoing(SBObject<MailOutgoingMessage> *message, BOOL saving) {
    [message closeSaving:(saving ? MailSaveOptionsYes : MailSaveOptionsNo) savingIn:nil];
}

static NSArray<NSString *> *MailCTLStrings(SBElementArray *items, NSString *selectorName) {
    NSMutableArray<NSString *> *values = [NSMutableArray array];
    for (id value in [items arrayByApplyingSelector:NSSelectorFromString(selectorName)] ?: @[]) {
        if ([value isKindOfClass:[NSString class]]) {
            [values addObject:value];
        }
    }
    return values;
}

NSArray<NSString *> *MailCTLAddresses(SBElementArray *recipients) {
    return MailCTLStrings(recipients, @"address");
}

NSArray<NSString *> *MailCTLNames(SBElementArray *items) {
    return MailCTLStrings(items, @"name");
}

SBObject<MailMailbox> *_Nullable MailCTLMakeMailbox(SBApplication *app, NSString *name) {
    return MailCTLMakeScriptingObject(app, @"mailbox", @{@"name": name});
}

// A category declared in a header and never implemented adds nothing to the
// class at run time, so `conformsToProtocol:` answers no, and Swift's `as?`
// asks the run time. This empty implementation is what puts Mail's protocols
// on SBObject where the run time can see them.
//
// The compiler is right that none of those methods are implemented here.
// ScriptingBridge answers every one of them by forwarding the selector to the
// application, which is the whole point of the framework.
#pragma clang diagnostic push
#pragma clang diagnostic ignored "-Wprotocol"
#pragma clang diagnostic ignored "-Wobjc-property-implementation"
@implementation SBObject (MailCTLScripting)
@end
#pragma clang diagnostic pop
